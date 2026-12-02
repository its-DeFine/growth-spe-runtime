"""Open the guest's current review on the owner device with its enrolled local signer."""

import argparse
import json
import os
import re
import secrets
import subprocess
from html import escape
from pathlib import Path

from ..contracts import digest
from .factbook_form import FormHandler, FormServer, page
from .guest_review import LIMIT, PLAN_OUTCOMES, ROUTE
from .item_review import ItemReview
from .live_review import sign_review
from .receipt_verifier import ConsumptionLedger, check_human_decision
from .review_authority import SignedReviewReceipt
from .review_continue import config_at
from .review_form import MACOS_OPEN, ReviewHandler, choice_count, require_artifact_signer


def request_guest(command, method, route, data=None):
    raw = json.dumps({"method": method, "route": route, "data": data or {}}).encode()
    if len(raw) > LIMIT:
        raise ValueError("This form exceeds the private connection limit. Shorten the comments.")
    res = subprocess.run(command, input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         check=True, timeout=55)
    return json.loads(res.stdout)


def check_packet(packet, config_path):
    config = config_at(config_path)
    require_artifact_signer(config)
    unsigned = SignedReviewReceipt.model_validate_json(json.dumps(packet["unsigned"]))
    receipt = unsigned.receipt
    signer = config.review_signer
    verifier = config.trust.verifier(config_path.parent, ConsumptionLedger())
    if (unsigned.signature != "unsigned" or unsigned.key_id != signer.key_id
            or receipt.actor.issuer != signer.issuer or receipt.actor.subject != signer.issuer
            or receipt.request.id != "stage-review" or receipt.request.version != "1"
            or receipt.request.sha256 != digest(unsigned.binding.model_dump(mode="json"))
            or receipt.actor.delegation is not None or receipt.revocation_version != verifier.revocations.version
            or not re.fullmatch(r"[0-9a-f]{64}", packet["gate"])
            or check_human_decision(packet["decision"], unsigned, unsigned.binding)
            or verifier.verify(unsigned, unsigned.binding) != ["signature_invalid"]):
        raise ValueError("The signing request does not match the enrolled owner, audience, time or draft.")
    ballot = None
    if receipt.candidate:
        ballot = ItemReview.model_validate_json(json.dumps(packet["ballot"]))
        if (receipt.candidate.id != "item-review" or digest(ballot.model_dump(mode="json")) != receipt.candidate.sha256
                or ballot.subject != receipt.subject or (ballot.research and ballot.research.run != receipt.continuation_id)):
            raise ValueError("The displayed selections differ from the signing request.")
    elif packet["ballot"] is not None:
        raise ValueError("A whole-stage decision cannot contain item choices.")
    return unsigned, ballot, verifier, signer.sign_with


def confirmation(packet, config, challenge):
    unsigned, ballot, _, _ = check_packet(packet, config)
    r = unsigned.receipt
    rows = []
    plan_summary = ""
    if ballot:
        for name, choice in ballot.choices.items():
            if unsigned.binding.kind == "plan":
                kind, _, item = name.partition(":")
                candidate, _, stamp = item.rpartition(":")
                if kind in ("research", "idea") and candidate and re.fullmatch(r"[a-f0-9]{64}", stamp):
                    label = "Research brief" if kind == "research" else "Recommendation"
                    name = f"{label} · {candidate} ({stamp[:8]})"
            rows.append((name, choice.selected, choice.comment))
        if unsigned.binding.kind == "plan":
            plan_summary = ("<p>You selected " + choice_count(ballot.choices.values(), "plan item")
                            + ". Signing records your final choices. Running a test or spending money "
                              "requires separate approval.</p>")
        if ballot.research:
            rows.extend((row.statement, row.selected, row.comment) for row in ballot.research.rows)
    labels = {True: "Yes", False: "No", None: "Pending"}
    choices = "".join(f"<li>{escape(name)} · {labels[vote]}{(' · ' + escape(note)) if note else ''}</li>"
                      for name, vote, note in rows)
    verb = {"approve": "Approve", "change": "Accept the selected changes", "reject": "Reject"}[packet["decision"]]
    return page("Confirm on your owner device",
                f"<p>{verb} · {escape(unsigned.binding.kind)}</p>{plan_summary}<p>Run <code>{escape(r.continuation_id)}</code></p>"
                f"<p>Draft <code>{escape(r.subject.sha256)}</code></p>"
                + (f"<details open><summary>Selected items and comments</summary><ul>{choices}</ul></details>"
                   if rows else "<p>This decision covers the whole draft.</p>")
                + f'<form action="confirm/{challenge}" method="post"><button>Sign this decision</button></form>'
                  '<p><a href="./">Return to review</a></p>')


class OwnerHandler(FormHandler):
    content_policy = ReviewHandler.content_policy

    def render(self, method, route):
        try:
            data = self.form_data() if method == "POST" and route.endswith("/submit") else {}
            reply = request_guest(self.server.command, method, route, data)
            if reply["status"] == 200 and reply["type"] == "application/json":
                packet = json.loads(reply["body"])
                if route.split("/")[0] != packet["gate"] or (data and
                        data.get("draft") != packet["unsigned"]["receipt"]["subject"]["sha256"]):
                    raise ValueError("The guest returned a decision for another review.")
                if data and (data.get("action") not in {"advance", "reject"} or
                        (data["action"] == "reject") != (packet["decision"] == "reject" and packet["ballot"] is None)):
                    raise ValueError("The guest returned a different whole-stage decision.")
                nonce = secrets.token_urlsafe(24)
                html = confirmation(packet, self.server.config, nonce)
                self.server.confirmation = (nonce, packet)
                # The confirmation form and return link use the owner's capability root.
                html = html.replace('action="confirm/', 'action="../confirm/').replace('href="./"', 'href="../"')
                self.show(html)
            elif reply["type"].startswith("text/html"):
                self.show(reply["body"], int(reply["status"]))
            else:
                raise ValueError("The review service returned an unexpected response.")
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            self.show(page("Review unavailable", "<p>Check the current stage and private connection.</p>"), 503)

    def do_GET(self):
        if self.route() != "":
            self.show(page("Page unavailable", ""), 404)
            return
        self.render("GET", "")

    def do_POST(self):
        route = self.route()
        if route is None or self.headers.get("Origin") != self.server.origin:
            self.show(page("Request refused", ""), 403)
            return
        if ROUTE.fullmatch(route) and route.endswith(("/submit", "/prepared")):
            self.render("POST", route)
            return
        current = self.server.confirmation
        if not current or route != "confirm/" + current[0]:
            self.show(page("Decision expired", "<p>Open the current review to prepare it again.</p>"), 409)
            return
        try:
            if int(self.headers.get("Content-Length", "0")) != 0:
                raise ValueError("The confirmation cannot change a prepared decision.")
            packet = current[1]
            unsigned, ballot, verifier, command = check_packet(packet, self.server.config)
            # Recontact the guest before invoking the signer. The guest checks the gate again on receipt.
            ready = request_guest(self.server.command, "POST", packet["gate"] + "/prepared")
            if (ready["status"] != 200 or ready["type"] != "application/json"
                    or json.loads(ready["body"]) != packet):
                raise ValueError("The stage is no longer waiting for this signature.")
            self.server.confirmation = None
            signed = sign_review(unsigned, verifier, command)
            reply = request_guest(self.server.command, "POST", packet["gate"] + "/signed",
                                  {"envelope": signed.model_dump_json(by_alias=True)})
            if reply["status"] != 200 or reply["type"] != "application/json":
                raise ValueError("The guest has not confirmed acceptance of the decision.")
            accepted = json.loads(reply["body"])
            outcome = accepted.pop("cycle_outcome", None) if signed.binding.kind == "plan" and isinstance(accepted, dict) else None
            if accepted != {"accepted": True, "run": signed.receipt.continuation_id, "receipt_id": signed.receipt_id}:
                raise ValueError("The guest has not confirmed acceptance of the decision.")
            if signed.binding.kind == "plan":
                complete = outcome in PLAN_OUTCOMES and (outcome == "plan: rejected") == (packet["decision"] == "reject")
                message = PLAN_OUTCOMES[outcome] if complete else "The workflow accepted your final Plan decision."
                if ballot and ballot.choices:
                    message += " You selected " + choice_count(ballot.choices.values(), "plan item") + "."
                self.show(page("Cycle complete" if complete else "Final Plan review complete",
                               f'<p>{message}</p><p><a href="../">View cycle status</a></p>'))
                return
            self.show(page("Decision recorded", '<p>The workflow accepted your signed decision.</p>'
                           '<p><a href="../">Open the current review</a></p>'))
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            self.show(page("Acceptance unconfirmed", '<p>Reopen the current review to check the workflow.</p>'
                           '<p><a href="../">Open current review</a></p>'), 409)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Enrolled owner-side artifact review configuration")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("transport", nargs=argparse.REMAINDER, help="Fixed authenticated guest exchange command after --")
    args = parser.parse_args(argv)
    command = args.transport
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("Supply the enrolled private transport command after --.")
    os.umask(0o077)
    require_artifact_signer(config_at(args.config))
    with FormServer(None, 0, OwnerHandler) as server:
        server.config, server.command, server.confirmation = args.config.resolve(), command, None
        url = server.origin + server.prefix
        if args.open and MACOS_OPEN:
            subprocess.run([MACOS_OPEN, url], check=True, timeout=5)
        else:
            print(url, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
