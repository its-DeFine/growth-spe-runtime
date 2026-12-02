"""Loopback-only form for adding signed records to the existing operator inbox."""

from __future__ import annotations

import argparse
import secrets
import sys
from datetime import UTC, datetime
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .factbook_intake import FACT_SLOTS, PRIORITY, FactBookForm, FormError
from .operator_intake import OperatorStatement, StatementReplayed

VIEWS = {"world": "World", "livepeer": "Livepeer", "spe": "SPE"}
KINDS = {"truth": "Free-form truth", "fact": "Fact", "correction": "Correction", "priority": "Priority"}
STYLE = """
* { box-sizing: border-box }
body { margin: 0; background: #f4f4ef; color: #20352d; font: 1rem/1.5 system-ui, sans-serif }
main { max-width: 43rem; margin: 5vh auto; padding: clamp(1.2rem, 4vw, 3rem);
       background: #fff; border: 1px solid #c7d4cc; border-top: .35rem solid #296549 }
h1 { font: 2.3rem/1.1 Georgia, serif; margin: 0 0 1rem }
label { display: block; font-weight: 600; margin: 1rem 0 }
input, select, textarea { display: block; width: 100%; margin-top: .25rem; padding: .55rem;
                          border: 1px solid #88998f; border-radius: .25rem; color: inherit; font: inherit }
textarea { min-height: 5rem } button { background: #21583f; color: white; border: none;
  border-radius: .3rem; padding: .7rem 1.15rem; font: inherit; cursor: pointer }
a { color: #21583f } pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f0f3ef;
  padding: 1rem; font-size: .9rem } fieldset { border: 1px solid #c7d4cc }
"""


def option(value, label):
    return f'<option value="{escape(value, quote=True)}">{escape(label)}</option>'


def choices(items):
    return "".join(option(value, label) for value, label in items)


def field_label(slot):
    return " / ".join(part.replace("_", " ") for part in slot.split(".")[1:])


def page(title, body):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · SPE fact book</title><style>{STYLE}</style></head>
<body><main><h1>{escape(title)}</h1>{body}</main></body></html>"""


def start_page():
    return page("Add to the fact book", f"""
<form method="get" action="compose">
<label>View<select name="view">{choices(VIEWS.items())}</select></label>
<label>Type<select name="kind">{choices(KINDS.items())}</select></label>
<p>Choose SPE to rank its goals.</p><button>Continue</button></form>""")


def compose_page(book: FactBookForm, view: str, kind: str):
    if view not in VIEWS or kind not in KINDS:
        raise FormError("Choose a view and a record type.")
    if kind == "truth":
        return page(f"{VIEWS[view]} · Free-form truth", f"""
<form method="post" action="preview">
<input type="hidden" name="view" value="{view}"><input type="hidden" name="kind" value="truth">
<label>Statement<textarea name="statement" required maxlength="20000"></textarea></label>
<label>Source URL or note (optional)<input name="source"></label>
<label>Expires after (optional)<input name="expires" placeholder="7d"></label>
<button>Preview signed record</button></form>""")
    specs = [spec for spec in FACT_SLOTS.values() if spec.model == view]
    if kind == "priority":
        if view != PRIORITY.model:
            raise FormError("Priorities rank the goals in the SPE view.")
        if not book.charter.goals:
            raise FormError("The selected edition has no SPE goals to rank.")
        ranks = {goal: i for i, goal in enumerate(book.charter.priority, 1)}
        controls = "<fieldset><legend>Goal order</legend><p>Use 1 for first. Leave unranked goals blank.</p>"
        for goal in book.charter.goals:
            controls += (f'<label>{escape(goal.words)}<input type="number" min="1" step="1" '
                         f'name="rank:{escape(goal.id, quote=True)}" value="{ranks.get(goal.id, "")}"></label>')
        controls += "</fieldset>"
        specs = [PRIORITY]
    else:
        if kind == "correction":
            targets = [f for f in book.facts.values() if f.model == view]
            if not targets:
                raise FormError("This edition has no current facts you can correct in this view.")
            items = [(f.fact_id, f"{field_label(f.slot)} · {f.value} · {f.fact_id}") for f in targets]
            controls = f'<label>Fact to retract<select name="target">{choices(items)}</select></label>'
            specs = [FACT_SLOTS[f.slot] for f in targets]
        else:
            items = [(s.slot, f"{field_label(s.slot)} ({s.value_type})") for s in specs]
            controls = f'<label>Fact-book field<select name="slot">{choices(items)}</select></label>'
        controls += """<label>Value<input name="value" aria-describedby="hint"></label>
<p id="hint">For text, leave the value blank to use your statement.
For a number or address, enter the exact value.</p>"""
    days = sorted({s.freshness_days for s in specs})
    freshness = choices((str(n), f"{n} days") for n in days)
    return page(f"{VIEWS[view]} · {KINDS[kind]}", f"""
<form method="post" action="preview">
<input type="hidden" name="view" value="{view}"><input type="hidden" name="kind" value="{kind}">
<label>Statement<textarea name="statement" required maxlength="20000"></textarea></label>
{controls}
<label>Source URL or note<textarea name="source" required></textarea></label>
<label>Freshness class<select name="freshness">{freshness}</select></label>
<button>Preview signed record</button></form><p><a href="./">Change view or type</a></p>""")


def fields(encoded: str) -> dict[str, str]:
    try:
        parsed = parse_qs(encoded, keep_blank_values=True, errors="strict", max_num_fields=1024)
    except ValueError:
        raise FormError("The form data is invalid or too large.") from None
    if any(len(values) != 1 for values in parsed.values()):
        raise FormError("The request contains a duplicate field.")
    return {name: values[0] for name, values in parsed.items()}


class FormServer(HTTPServer):
    def __init__(self, book: FactBookForm, port: int, handler=None):
        self.book = book
        self.prefix = "/" + secrets.token_urlsafe(24) + "/"
        self.preview: OperatorStatement | None = None
        super().__init__(("127.0.0.1", port), handler or FormHandler)

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server_port}"


class FormHandler(BaseHTTPRequestHandler):
    server: FormServer
    timeout = 10
    content_policy = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"

    def log_message(self, *_):
        # Requests contain a temporary private URL.
        pass

    def show(self, html, status=200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Keep the private path out of referrers and retain Origin on same-origin form posts.
        self.send_header("Referrer-Policy", "strict-origin")
        self.send_header("Content-Security-Policy", self.content_policy)
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            return None
        path = urlsplit(self.path).path
        if path.startswith(self.server.prefix):
            return path[len(self.server.prefix):]
        return None

    def do_GET(self):
        route = self.route()
        if route == "":
            self.show(start_page())
        elif route == "compose":
            try:
                query = fields(urlsplit(self.path).query)
                self.show(compose_page(self.server.book, query.get("view", ""), query.get("kind", "")))
            except FormError as exc:
                self.refused(exc)
        else:
            self.show(page("Page unavailable", ""), 404)

    def refused(self, error):
        self.show(page("Check your entry", f'<p>{escape(str(error))}</p><a href="./">Return to the form</a>'), 400)

    def form_data(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= 256_000 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise FormError("Invalid form data.")
        return fields(self.rfile.read(length).decode("utf-8"))

    def do_POST(self):
        route = self.route()
        if route not in {"preview", "submit"} or self.headers.get("Origin") != self.server.origin:
            self.show(page("Request refused", ""), 403)
            return
        try:
            data = self.form_data()
            now = datetime.now(UTC)
            if route == "preview":
                if data.get("kind") not in KINDS or "proposal" in data:
                    raise FormError("Choose a record type from the form.")
                record = self.server.book.preview(data, now)
                self.server.preview = record
                claim, = record.claims
                value = " → ".join(claim.value) if isinstance(claim.value, list) else claim.value
                target = f"<p>Retracts <code>{escape(claim.supersedes)}</code></p>" if claim.supersedes else ""
                if isinstance(value, dict):
                    value = value.get("statement", record.text)
                raw = escape(record.model_dump_json(by_alias=True))
                self.show(page("Review the signed record", f"""
<p>{VIEWS[claim.model]} · {escape(field_label(claim.slot))}<br><strong>{escape(value)}</strong></p>{target}
<details open><summary>Exact inbox record, including signature</summary><pre>{raw}</pre></details>
<form method="post" action="submit">
<input type="hidden" name="preview" value="{escape(record.statement_id, quote=True)}">
<button>Submit to inbox</button></form><p><a href="./">Start again</a></p>"""))
            else:
                record = self.server.preview
                if not record or data != {"preview": record.statement_id}:
                    raise FormError("Open a new preview before submitting.")
                result = self.server.book.submit(record, now)
                title = "Saved to the inbox" if result == "written" else "Already in the inbox"
                self.show(page(title, f"<p>Statement ID <code>{escape(record.statement_id)}</code></p>"
                               '<p>The next intake can read this record.</p><a href="./">Add another entry</a>'))
        except FormError as exc:
            self.refused(exc)
        except (UnicodeError, StatementReplayed, OSError, ValueError):
            self.show(page("Could not save or read this entry", "<p>Check the inbox and open a new preview.</p>"), 400)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="qualified runtime configuration")
    parser.add_argument("--admission", required=True, help="Knowledge admission digest for the source edition")
    parser.add_argument("--inbox", type=Path, required=True, help="private directory for operator statements")
    parser.add_argument("--operator", required=True, help="registered operator ID")
    parser.add_argument("--key-id", required=True, help="operator's public signing key ID")
    parser.add_argument("--port", type=int, default=0, help="loopback port (default: choose an available port)")
    parser.add_argument("--sign-with", required=True, nargs=argparse.REMAINDER,
                        help="local command and arguments (last option). Reads bytes and returns a raw Ed25519 signature")
    args = parser.parse_args(argv)
    if not args.sign_with or not 0 <= args.port <= 65535:
        parser.error("Supply a signing command and a valid port.")
    try:
        book = FactBookForm.open(args.config, args.admission, args.inbox, args.operator, args.key_id,
                                 tuple(args.sign_with))
        book.verifier()
        with FormServer(book, args.port) as server:
            print(server.origin + server.prefix, flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError):
        print("Could not open the form. Check the local port, runtime config, admission, public trust and inbox permissions.",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
