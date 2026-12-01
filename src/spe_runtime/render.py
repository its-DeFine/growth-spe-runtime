"""Private review HTML only; no network, scripts or publication transport."""

from html import escape


def report_html(artifact):
    items = []
    for item in artifact["items"]:
        items.append(
            f"<li><blockquote>{escape(item['excerpt'])}</blockquote>"
            f'<a href="{escape(item["citation"], quote=True)}" rel="noreferrer">Source</a> '
            f"— {escape(item['observed_at'])} — {escape(item['confidence'])}</li>"
        )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>SPE private draft</title>'
        "<h1>PRIVATE DRAFT — not published or independently verified</h1>"
        "<p>Untrusted attributed extracts; human rights/privacy review required.</p><ul>"
        + "".join(items)
        + "</ul></html>"
    )
