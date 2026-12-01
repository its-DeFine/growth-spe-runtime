"""Make the SDK connect to the lab through a real local mTLS boundary."""

import asyncio
import ssl
from datetime import UTC, datetime, timedelta

import pytest
from conftest import TEMPORAL
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.x509.oid import NameOID
from temporalio.api.workflowservice.v1 import GetSystemInfoRequest

from spe_runtime.v2.runtime_config import Server


@pytest.fixture
def local_pki(tmp_path):
    now = datetime.now(UTC)

    def issue(name, issuer=None):
        key = generate_private_key(SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (
            x509.CertificateBuilder().subject_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        )
        if issuer is None:
            cert = builder.issuer_name(subject).sign(key, SHA256())
        else:
            issuer_cert, issuer_key = issuer
            cert = (
                builder.issuer_name(issuer_cert.subject)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
                .sign(issuer_key, SHA256())
            )
        return cert, key

    ca = issue("test-ca")
    paths = {}
    for stem, (cert, key) in (("ca", ca), ("server", issue("localhost", ca)), ("client", issue("worker", ca))):
        cert_path = tmp_path / f"{stem}.cert"
        key_path = tmp_path / f"{stem}.key"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        # Ephemeral test keys stay inside pytest's private temporary directory.
        key_path.touch(mode=0o600)
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ))
        paths[stem] = (cert_path, key_path)
    return paths


@pytest.mark.skipif(not TEMPORAL.is_file(), reason="local Temporal CLI is not installed")
def test_sdk_authenticates_the_server_and_sends_its_client_certificate(tmp_path, local_pki, monkeypatch):
    from support import local_server

    for name, file in (
        ("SPE_TEST_TLS_CA", local_pki["ca"][0]),
        ("SPE_TEST_TLS_CERT", local_pki["client"][0]),
        ("SPE_TEST_TLS_KEY", local_pki["client"][1]),
    ):
        monkeypatch.setenv(name, str(file))

    async def run():
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.verify_mode = ssl.CERT_REQUIRED
        tls.load_verify_locations(cafile=local_pki["ca"][0])
        tls.load_cert_chain(*local_pki["server"])
        tls.set_alpn_protocols(["h2"])
        observed = asyncio.Event()
        peers = set()
        async with local_server(tmp_path) as env:
            _, _, port = env.client.service_client.config.target_host.rpartition(":")

            async def copy(source, destination):
                while data := await source.read(65536):
                    destination.write(data)
                    await destination.drain()

            async def relay(reader, writer):
                peers.add(writer)
                peer = writer.get_extra_info("peercert")
                assert peer["subject"] == ((("commonName", "worker"),),)
                observed.set()
                remote_reader, remote_writer = await asyncio.open_connection("127.0.0.1", int(port))
                pipes = [asyncio.create_task(copy(reader, remote_writer)),
                         asyncio.create_task(copy(remote_reader, writer))]
                try:
                    await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for pipe in pipes:
                        pipe.cancel()
                    await asyncio.gather(*pipes, return_exceptions=True)
                    remote_writer.close()
                    writer.close()

            async with await asyncio.start_server(relay, "127.0.0.1", 0, ssl=tls) as proxy:
                address = f"localhost:{proxy.sockets[0].getsockname()[1]}"
                conf = Server(
                    address=address, namespace="default", task_queue="spe-test", auth="mtls",
                    root_ca_file_ref="SPE_TEST_TLS_CA", client_cert_file_ref="SPE_TEST_TLS_CERT",
                    client_key_file_ref="SPE_TEST_TLS_KEY",  # pragma: allowlist secret - environment name
                )
                try:
                    client = await conf.connect()
                    await client.workflow_service.get_system_info(GetSystemInfoRequest())
                    assert observed.is_set()
                finally:
                    for peer in peers:
                        peer.transport.abort()

    asyncio.run(asyncio.wait_for(run(), timeout=20))


def test_local_dev_accepts_only_literal_loopback_without_credentials():
    from pydantic import ValidationError

    options = dict(namespace="default", task_queue="spe-local", auth="local-dev")
    assert Server(address="127.0.0.1:7233", **options).address == "127.0.0.1:7233"
    for address in ("localhost:7233", "0.0.0.0:7233", "temporal.example:7233"):
        with pytest.raises(ValidationError):
            Server(address=address, **options)
    with pytest.raises(ValidationError):
        Server(address="127.0.0.1:7233", api_key_ref="NO_KEY", **options)
