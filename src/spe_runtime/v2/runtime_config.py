"""Operator-owned qualification settings; secrets are resolved only by reference."""

from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field, SecretStr, ValidationError, model_validator
from temporalio.client import Client
from temporalio.service import TLSConfig

from .contracts import ID, Closed, Hash
from .model_port import UnknownRole
from .provider_ledger import Budget
from .provider_routing import EnvRef, ModelRouting, environment
from .receipt_verifier import FINAL_REVIEWER_ROLE, ReceiptVerifier
from .review_authority import IssuerRegistry, RevocationSnapshot, _b64url
from .role_evaluator import RoleCalibration
from .run_report import safe_url
from .trace_export import TraceExportConfig

ED25519 = "Ed25519"


def parse_private_document(raw: bytes, validate, name: str):
    """Validation diagnostics can otherwise copy private fields into stderr or Temporal history."""
    try:
        return validate(raw)
    except ValidationError as error:
        raise ValueError(f"Invalid {name} (validation error count: {error.error_count()})") from None
    except UnknownRole:
        raise ValueError(f"Invalid {name} (unknown model role)") from None


class Server(Closed):
    address: Annotated[str, Field(pattern=r"^(?:[a-zA-Z0-9._-]+|\[[0-9A-Fa-f:]+\]):[0-9]{1,5}$")]
    namespace: ID
    task_queue: ID
    auth: Literal["mtls", "api_key", "local-dev"]
    root_ca_file_ref: EnvRef | None = None
    client_cert_file_ref: EnvRef | None = None
    client_key_file_ref: EnvRef | None = None
    api_key_ref: EnvRef | None = None

    @model_validator(mode="after")
    def check_auth(self):
        if self.auth == "local-dev":
            if self.address.rsplit(":", 1)[0] != "127.0.0.1" or any((
                self.root_ca_file_ref, self.client_cert_file_ref, self.client_key_file_ref, self.api_key_ref,
            )):
                raise ValueError("local-dev requires literal IPv4 loopback and no credentials")
        elif self.auth == "mtls":
            if not self.client_cert_file_ref or not self.client_key_file_ref or self.api_key_ref:
                raise ValueError("mTLS requires client certificate and key file references only")
        elif not self.api_key_ref or self.client_cert_file_ref or self.client_key_file_ref:
            raise ValueError("API key authentication requires its environment reference only")
        if not 0 < int(self.address.rsplit(":", 1)[1]) <= 65535:
            raise ValueError("invalid Temporal server port")
        return self

    async def connect(self, *, plugins=()):
        # Server authorization for the dedicated namespace is provisioned separately.
        def read(ref):
            return Path(environment(ref)).read_bytes() if ref else None

        if self.auth == "local-dev":
            return await Client.connect(
                self.address, namespace=self.namespace, plugins=plugins, connect_timeout=timedelta(seconds=10),
            )
        tls = TLSConfig(
            server_root_ca_cert=read(self.root_ca_file_ref),
            client_cert=read(self.client_cert_file_ref),
            client_private_key=read(self.client_key_file_ref),
        )
        key = SecretStr(environment(self.api_key_ref)) if self.api_key_ref else None
        return await Client.connect(
            self.address, namespace=self.namespace, tls=tls, plugins=plugins,
            api_key=key.get_secret_value() if key else None, connect_timeout=timedelta(seconds=10),
        )


class Trust(Closed):
    audience: ID
    registry: str
    revocations: str

    def verifier(self, config_root: Path, ledger, *, role=FINAL_REVIEWER_ROLE):
        # Re-read trusted material on each verification activity, so rotation and
        # revocations are not tied to the worker process lifetime.
        registry = parse_private_document((config_root / self.registry).read_bytes(),
                                          IssuerRegistry.model_validate_json, "issuer registry")
        snapshot = parse_private_document((config_root / self.revocations).read_bytes(),
                                          RevocationSnapshot.model_validate_json, "revocation snapshot")
        now = datetime.now(UTC)
        if not (registry.issued <= now and snapshot.issued <= now < snapshot.next_update):
            raise ValueError("approval trust is missing, future-dated or stale")
        authorized = False
        for issuer in registry.issuers:
            if len({key.key_id for key in issuer.keys}) != len(issuer.keys):
                raise ValueError("approval key IDs must be unique within an issuer")
            for key in issuer.keys:
                if key.alg != ED25519 or len(_b64url(key.public_key)) != 32:
                    raise ValueError("qualified trust requires Ed25519 public keys")
                if (role in issuer.roles and self.audience in issuer.audiences
                        and issuer.issuer not in snapshot.issuers
                        and f"{issuer.issuer}/{key.key_id}" not in snapshot.keys
                        and key.not_before <= now < key.not_after):
                    authorized = True
        if not authorized:
            raise ValueError("no current non-revoked approval key matches role and audience")
        return ReceiptVerifier(
            audience=self.audience, registry=registry, revocations=snapshot, ledger=ledger,
            verifiers={ED25519: Ed25519Verifier()}, clock=lambda: datetime.now(UTC), mode="operate",
            expected_role=role,
        )


class Ed25519Verifier:
    alg = ED25519

    def verify(self, public_key, message, signature):
        try:
            Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        except (InvalidSignature, ValueError):
            return False
        return True


class TruthIntakeConfig(Closed):
    inbox: str
    operator: ID
    key_id: ID
    sign_with: Annotated[tuple[str, ...], Field(min_length=1)]


class ReviewSigner(Closed):
    issuer: ID
    key_id: ID
    sign_with: Annotated[tuple[str, ...], Field(min_length=1)]


class PhoenixGrading(Closed):
    enabled: bool = False
    endpoint: str | None = None
    project: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,95}$")] | None = None
    content: Literal["review_text"] | None = None
    grader: Literal["human", "agent"] = "agent"
    api_key_ref: EnvRef | None = None
    calibration: RoleCalibration | None = None

    @model_validator(mode="after")
    def private_endpoint(self):
        if not self.enabled:
            return self
        if not self.endpoint or not self.project or self.content != "review_text":
            raise ValueError("Enable review text on an explicitly named private Phoenix project.")
        url = urlsplit(self.endpoint)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or
                url.query or url.fragment or url.path not in ("", "/") or self.project == "default"):
            raise ValueError("Select a private Phoenix endpoint and a named project.")
        if url.scheme == "http":
            try:
                local = ip_address(url.hostname).is_loopback
            except ValueError:
                local = url.hostname in {"localhost", "phoenix"}
            if not local:
                raise ValueError("Use HTTPS for a remote Phoenix endpoint.")
        return self


class RuntimeConfig(Closed):
    phoenix_grading: PhoenixGrading | None = Field(default=None, exclude_if=lambda value: value is None)
    private_context_file: str | None = Field(default=None, exclude_if=lambda value: value is None)
    source_catalog: Literal["livepeer-7", "ecosystem-25", "gpu-market-v1"] = "livepeer-7"
    review_signer: ReviewSigner | None = None
    truth: TruthIntakeConfig | None = None
    state_dir: str
    server: Server
    trust: Trust
    models: ModelRouting
    budget: Budget
    admissions: tuple[Hash, ...]
    live_models: bool = False
    trace: TraceExportConfig = TraceExportConfig()
    phoenix_trace_base: str | None = None
    temporal_ui_base: str | None = None

    @model_validator(mode="after")
    def qualify(self):
        if (not self.admissions and self.server.auth != "local-dev") or len(self.admissions) != len(set(self.admissions)):
            raise ValueError("list unique admitted run manifest digests")
        for value in (self.phoenix_trace_base, self.temporal_ui_base):
            if value is not None and safe_url(value) != value:
                raise ValueError("use a literal HTTP(S) base URL without credentials or parameters")
        if self.phoenix_trace_base and not self.trace.enabled:
            raise ValueError("a Phoenix trace link requires configured export")
        return self
