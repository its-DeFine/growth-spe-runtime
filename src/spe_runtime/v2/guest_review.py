"""A loopback review on the workflow host. Only the owner device can sign a decision."""

import argparse
import asyncio
import json
import os
import re
import sys
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from temporalio.exceptions import TemporalError

from ..contracts import digest
from .factbook_form import FormHandler, FormServer, page
from .item_review import ItemReview
from .live_review import unsigned_review
from .qualified_worker import Runtime, private_dir, write_immutable
from .receipt_verifier import HUMAN_TO_RECEIPT, ConsumptionLedger, check_human_decision
from .review_authority import SignedReviewReceipt
from .review_form import PendingReview, ReviewHandler, current_review
from .run_report import replace_file
from .runtime_config import RuntimeConfig, parse_private_document

ROUTE = re.compile(r"(?:[a-f0-9]{64}/(?:submit|prepared|signed))?")
LIMIT = 256 * 1024
PLAN_OUTCOMES = {
    "approved": "The signed private plan is recorded.",
    "approved research plan": "The selected research briefs are recorded for further review.",
    "plan: rejected": "The final Plan decision closed this cycle without an approved plan.",
}


def state_for(config):
    settings = parse_private_document(config.read_bytes(), RuntimeConfig.model_validate_json, "runtime configuration")
    return private_dir(config.resolve().parent / settings.state_dir)


def bookmark(state):
    path = state / "guest-review.url"
    if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
        raise ValueError("The review bookmark must belong to the service account with private permissions.")
    url = path.read_text().strip()
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/[A-Za-z0-9_-]{32}/", url):
        raise ValueError("Invalid private review bookmark.")
    return url


class GuestReview(PendingReview):
    detached = True

    @property
    def reference(self):
        return digest([self.pending["workflow"], self.pending["run"], self.gate.token, self.pending["binding"]])

    @property
    def submit_path(self):
        return "submit" if getattr(self, "form_from_post", False) else self.reference + "/submit"

    @property
    def prepared_file(self):
        return self.runtime.state / "guest-review-requests" / (self.reference + ".json")

    async def record(self, decision, candidate, output):
        unsigned, _ = unsigned_review(self.config, self.pending, self.issuer, self.key_id, decision,
                                      candidate=candidate, approved_output=output)
        self.packet = {"unsigned": unsigned.model_dump(mode="json", by_alias=True), "decision": decision,
                       "workflow": self.pending["workflow"], "stage": self.admission.kind, "gate": self.reference,
                       "ballot": None}
        if candidate:
            self.packet["ballot"] = self.runtime.content.get(candidate, ItemReview).model_dump(mode="json")
        private_dir(self.prepared_file.parent)
        replace_file(self.prepared_file, json.dumps(self.packet))

    async def accept(self, signed):
        raw = signed.model_copy(update={"signature": "unsigned"})
        packet = json.loads(self.prepared_file.read_bytes())
        if raw.model_dump(mode="json", by_alias=True) != packet["unsigned"]:
            raise ValueError("This signature has no matching prepared decision.")
        r = signed.receipt
        decision = next((k for k, v in HUMAN_TO_RECEIPT.items() if v == r.decision), None)
        if (signed.binding.model_dump(mode="json") != self.pending["binding"]
                or r.continuation_id != self.pending["run"] or r.subject != self.subject
                or signed.key_id != self.key_id or r.actor.issuer != self.issuer
                or check_human_decision(decision, signed, signed.binding)):
            raise ValueError("The signing request differs from this waiting stage.")
        verifier = self.runtime.config.trust.verifier(self.config.parent, ConsumptionLedger())
        if verifier.verify(signed, signed.binding):
            raise ValueError("The owner signature is invalid, expired or no longer trusted.")
        if r.candidate and self.admission.kind == "knowledge":
            ballot = self.runtime.content.get(r.candidate, ItemReview)
            if ballot.research:
                self.refresh_research()
                if ballot.research.draft_digest != self.research.digest:
                    raise ValueError("The Knowledge choices changed after the signing request was prepared.")
        await super().record(decision, r.candidate, r.approved_output, verified_envelope=signed)


class GuestHandler(ReviewHandler):
    def prepare_book(self):
        active = self.server.config.with_name("active.json")
        runtime = Runtime(active)
        if runtime.state.resolve() != self.server.state.resolve():
            raise ValueError("The active workflow and the review service have different state.")
        _, pending = current_review(runtime, None)
        signer = runtime.config.review_signer
        # A single enrolled public reviewer can also be used on a host with no signer configuration.
        if signer:
            issuer, key = signer.issuer, signer.key_id
        else:
            verifier = runtime.config.trust.verifier(active.parent, ConsumptionLedger())
            now = verifier.clock()
            keys = [(i.issuer, k.key_id) for i in verifier.registry.issuers for k in i.keys
                    if verifier.expected_role in i.roles and verifier.audience in i.audiences
                    and k.not_before <= now < k.not_after and i.issuer not in verifier.revocations.issuers
                    and f"{i.issuer}/{k.key_id}" not in verifier.revocations.keys]
            if len(keys) != 1:
                raise ValueError("Configure the public identity of the owner reviewer.")
            issuer, key = keys[0]
        book = GuestReview(active, runtime, pending, issuer, key, (), artifact_click=True)
        self.server.book = asyncio.run(book.load())

    def show(self, html, status=200):
        book = self.server.book
        if (book and status == 200 and book.prepared_file.is_file()
                and 'name="draft"' in html):
            action = f'{book.reference}/prepared' if self.command == "GET" else "prepared"
            form = (f'<form action="{action}" method="post"><button>Reopen saved decision for signature</button></form>')
            html = html.replace("</main>", form + "</main>")
        if self.command == "POST":
            html = html.replace('href="./"', 'href="../"')
        super().show(html, status)

    def route(self):
        # ReviewHandler dispatches its normal item form after the run-specific path check.
        return getattr(self, "form_route", super().route())

    def do_GET(self):
        if FormHandler.route(self) != "":
            self.show(page("Page unavailable", ""), 404)
            return
        try:
            current = json.loads((self.server.state / "current.json").read_bytes())
            if current.get("finished"):
                outcome = current["finished"]
                if outcome in PLAN_OUTCOMES:
                    self.show(page("Cycle complete", f"<p>{PLAN_OUTCOMES[outcome]}</p>"))
                else:
                    self.show(page("Cycle finished", f"<p>{escape(str(outcome))}</p>"))
                return
            if not current.get("stages"):
                self.show(page("Preparing the next review", "<p>Reload this page to see the current stage.</p>"))
                return
            self.prepare_book()
            super().do_GET()
        except FileNotFoundError:
            self.show(page("Waiting for the next review", "<p>Reload this page when the next stage is ready.</p>"))
        except (KeyError, ValueError, OSError, RuntimeError, TemporalError):
            self.show(page("Review unavailable", "<p>The current stage could not be verified. Reload to try again.</p>"), 503)

    def do_POST(self):
        route = FormHandler.route(self)
        if (not route or not ROUTE.fullmatch(route) or self.headers.get("Origin") != self.server.origin):
            self.show(page("Request refused", ""), 403)
            return
        try:
            self.prepare_book()
            book = self.server.book
            gate, action = route.split("/")
            if gate != book.reference:
                raise ValueError("This review belongs to a previous stage. Open the current review.")
            if action == "submit":
                book.form_from_post = True
                self.form_route = action
                super().do_POST()
            elif action == "prepared":
                if int(self.headers.get("Content-Length", "0")):
                    raise ValueError("A saved decision cannot be edited in this request.")
                book.packet = json.loads(book.prepared_file.read_bytes())
                self.decision_response("")
            else:
                data = FormHandler.form_data(self)
                if set(data) != {"envelope"} or len(data["envelope"].encode()) > 16384:
                    raise ValueError("A single signed review is required.")
                signed = SignedReviewReceipt.model_validate_json(data["envelope"])
                asyncio.run(book.accept(signed))
                accepted = {"accepted": True, "run": book.pending["run"], "receipt_id": signed.receipt_id}
                if book.admission.kind == "plan":
                    try:
                        current = json.loads((self.server.state / "current.json").read_bytes())
                    except (OSError, ValueError):
                        current = {}
                    if (current.get("cycle") == book.admission.cycle_id
                            and current.get("stages", {}).get("plan") == book.pending["admission"]
                            and current.get("finished") in PLAN_OUTCOMES):
                        accepted["cycle_outcome"] = current["finished"]
                self.send_json(accepted)
        except (KeyError, OSError, ValueError, TemporalError, RuntimeError):
            self.show(page("Review refused", "<p>Reload the current review and check the pending decision.</p>"), 409)

    def send_json(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def decision_response(self, message):
        if self.headers.get("Accept") == "application/json":
            self.send_json(self.server.book.packet)
        else:
            self.show(page("Owner signature required",
                           "<p>Open this review with the owner device to confirm and sign your choices.</p>"))


def make_server(config, port):
    state = state_for(config)
    server = FormServer(None, port, GuestHandler)
    try:
        path = state / "guest-review.url"
        if not path.exists():
            write_immutable(path, (server.origin + server.prefix + "\n").encode())
        url = bookmark(state)
        if not url.startswith(server.origin + "/"):
            raise ValueError("Use the review port recorded in the existing private bookmark.")
        server.prefix = urlsplit(url).path
        server.state, server.config = state, config.resolve()
        return server
    except BaseException:
        server.server_close()
        raise


def exchange(config, request):
    # The SSH/QGA entry can only reach this service, via its privately saved bookmark.
    method, route, data = request["method"], request["route"], request.get("data", {})
    if (not isinstance(route, str) or not ROUTE.fullmatch(route)
            or method != ("POST" if route else "GET") or not isinstance(data, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items())):
        raise ValueError("Invalid review request.")
    url = bookmark(state_for(config))
    parsed = urlsplit(url)
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=35) as client:
        res = client.request(method, url + route, data=data, headers={
            "Origin": f"{parsed.scheme}://{parsed.netloc}", "Accept": "application/json"})
        return {"status": res.status_code, "type": res.headers.get("Content-Type", ""), "body": res.text}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "exchange"])
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.action == "serve":
        if not 0 < args.port <= 65535:
            parser.error("Use a fixed review port.")
        with make_server(args.config, args.port) as server:
            server.serve_forever()
    else:
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT:
            parser.exit(1, "Review request exceeds the transport limit.\n")
        try:
            json.dump(exchange(args.config, json.loads(raw)), sys.stdout)
        except (KeyError, TypeError, ValueError, OSError, httpx.HTTPError):
            parser.exit(1, "Private review transport unavailable.\n")


if __name__ == "__main__":
    main()
