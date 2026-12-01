"""Private offline storage for the operator inbox view admitted to a Knowledge round."""

from base64 import b64decode, b64encode
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from .contracts import Closed, Hash, Pin
from .interfaces import KnowledgeGraphInput
from .operator_intake import RawInboxEntry, StatementInbox, parse_inbox_entry

_SNAPSHOT = "operator-inbox-snapshot"


class _InboxSnapshot(Closed):
    files: tuple[tuple[Hash, str | None], ...]

    def raw_entries(self) -> Iterable[RawInboxEntry]:
        for opaque_id, encoded in self.files:
            body = None if encoded is None else b64decode(encoded, validate=True)
            yield parse_inbox_entry(opaque_id, body)


@dataclass(frozen=True)
class OfflineKnowledgeInbox:
    """Admit once from the live inbox; resolve only the private saved bytes on replay.

    Keep the snapshot directory separate from the live inbox and the shared edition
    store. It contains original inputs, including files that intake may refuse.
    """

    directory: Path

    def admit(self, state: KnowledgeGraphInput, *, inbox: Path, include: Pin | None = None,
              approved: Iterable[bytes] = ()) -> KnowledgeGraphInput:
        if not inbox.is_dir():
            raise FileNotFoundError("operator inbox is unavailable")
        files = list(self.resolve(include).files) if include else []
        entries = (*StatementInbox(inbox).file_bodies(), *((sha256(raw).hexdigest(), raw) for raw in approved))
        files.extend((key, None if raw is None else b64encode(raw).decode("ascii")) for key, raw in entries)
        snapshot = _InboxSnapshot(files=tuple(dict.fromkeys(files)))
        body = snapshot.model_dump_json().encode()
        pin = Pin(id=_SNAPSHOT, version="1", sha256=sha256(body).hexdigest())
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self.directory / pin.sha256
        with NamedTemporaryFile(dir=self.directory) as staging:
            staging.write(body)
            staging.flush()
            # Publish a complete file atomically; identical concurrent admissions are safe.
            try:
                target.hardlink_to(staging.name)
            except FileExistsError:
                pass
        self.resolve(pin)
        return {**state, "operator_inbox_ref": pin}

    def resolve(self, pin: Pin) -> _InboxSnapshot:
        if pin.id != _SNAPSHOT or pin.version != "1":
            raise ValueError("not an operator inbox snapshot pin")
        body = (self.directory / pin.sha256).read_bytes()
        if sha256(body).hexdigest() != pin.sha256:
            raise ValueError("operator inbox snapshot does not match its pin")
        return _InboxSnapshot.model_validate_json(body)
