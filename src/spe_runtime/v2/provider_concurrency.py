"""Physical ownership of independent subscription calls on one ledger holder."""

import asyncio
import fcntl
import os
import re
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from temporalio import activity

from .model_port import CostGateClosed
from .skeleton import DESKS, SCOUTS


class WaitForProvider(Exception):
    """The caller releases the accounting lock before it waits for this physical sender."""


def parallel_lane(route, role, slot, request):
    if route.transport == "codex" and route.input_per_million is None and slot == "primary":
        if role in SCOUTS:
            return "scout:" + role
        if role == "desk_analyst" and request.get("desk") in DESKS:
            return "desk:" + request["desk"]
    return None


def lease_directory(ledger):
    return ledger.parent / (ledger.name + ".leases")


@contextmanager
def live_provider_lease(ledger, lease):
    """A shared probe conflicts only with the physical sender's exclusive lock."""
    if not re.fullmatch(r"[0-9a-f]{32}", lease):
        raise ValueError("Invalid provider reservation lease")
    try:
        fd = (lease_directory(ledger) / lease).open("rb")
    except FileNotFoundError:
        yield None
        return
    with fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield fd
        else:
            yield None


@contextmanager
def new_provider_lease(ledger):
    directory = lease_directory(ledger)
    directory.mkdir(mode=0o700, exist_ok=True)
    name = uuid4().hex
    path = directory / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield name
        finally:
            path.unlink(missing_ok=True)


def ready_reservations(ledger, db, scope, call_id, lane, month, *, accounting_only=False):
    held = {}
    for owner, ident, when, tokens, lease, other in db.execute("""
            SELECT c.scope,c.id,c.month,r.tokens,r.lease,r.lane FROM provider_calls c
            JOIN provider_reservations r ON r.scope=c.scope AND r.id=c.id WHERE c.usage IS NULL
            """):
        with live_provider_lease(ledger, lease) as active:
            if active is None:
                continue
            siblings = (lane and scope == owner and month == when and call_id != ident
                        and lane != other and lane.partition(":")[0] == other.partition(":")[0])
            if not siblings and not accounting_only:
                raise WaitForProvider(lease)
            held[owner, ident] = (tokens, lease)
    return held


def check_dispatch_deadline(deadline):
    if activity.in_activity():
        info = activity.info()
        now = datetime.now(UTC)
        if (activity.is_cancelled()
                or (info.start_to_close_timeout is not None and now >= info.started_time + info.start_to_close_timeout)
                or (info.schedule_to_close_timeout is not None and now >= info.scheduled_time + info.schedule_to_close_timeout)):
            raise asyncio.CancelledError("activity ended before provider dispatch")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CostGateClosed(["provider_capacity_wait_expired"], "before the call")
    return remaining


def wait_for_provider(ledger, lease, deadline):
    # flock has no portable timed wait; sleep only on an acknowledged physical owner.
    with live_provider_lease(ledger, lease) as active:
        if active is None:
            return
        interval = .1
        while True:
            remaining = check_dispatch_deadline(deadline)
            try:
                fcntl.flock(active, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(min(interval, remaining))
                interval = min(interval * 2, 1.0)
