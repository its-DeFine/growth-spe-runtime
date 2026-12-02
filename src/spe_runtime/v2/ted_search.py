"""Anonymous reads of published procurement notices from the EU Publications Office."""

import re
from datetime import date

from ..contracts import redact
from ..source_feeds import plain
from .operator_intake import credential_like

ENDPOINT = "https://api.ted.europa.eu/v3/notices/search"
NOTICE_URL = re.compile(r"https://ted\.europa\.eu/en/notice/-/detail/([1-9][0-9]{0,5}-[0-9]{4})")
SEARCH_FIELDS = ("publication-number", "publication-date", "notice-type", "buyer-name", "notice-title", "links")
READ_FIELDS = (*SEARCH_FIELDS, "description-lot", "description-proc", "contract-conclusion-date",
               "deadline-receipt-tender-date-lot", "change-notice-version-identifier", "non-award-justification")


def _text(value):
    text = redact(plain(value))
    text = re.split(r"(?i)\b(?:contact(?: person)?|persona de contacto|personne de contact|"
                    r"ansprechpartner|referente)\s*:", text, maxsplit=1)[0].strip()
    text = re.sub(r"(?i)\b(?:https?://|www\.)\S+|\b0x[0-9a-f]{40,64}\b", "[REDACTED]", text)
    text = re.sub(r"(?<!\w)\+?\d(?:[ ().-]*\d){6,}(?!\w)", "[NUMBER]", text)
    if credential_like(text):
        raise ValueError("Restricted notice text")
    return text


def _localized(field):
    """TED titles map language to text. Buyers and lot descriptions map language to lists."""
    if not isinstance(field, dict):
        raise TypeError("Invalid translated notice field")
    for lang in sorted(field, key=lambda key: (key != "eng", key)):
        values = field[lang]
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            raise TypeError("Invalid translated notice field")
        texts = [clean for value in values if isinstance(value, str) and (clean := _text(value))]
        if texts:
            return texts
    return []


def _date(raw):
    # TED date-only values carry a trailing Z or UTC offset, e.g. 2025-06-19+02:00.
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})?", raw):
        raise ValueError("Invalid notice date")
    return date.fromisoformat(raw[:10]).isoformat()


def _status(notice):
    kind = notice["notice-type"]
    if not isinstance(kind, str) or not re.fullmatch(r"[a-z0-9-]{1,40}", kind):
        raise ValueError("Invalid notice type")
    if kind == "can-modif" or notice.get("change-notice-version-identifier"):
        label = "change to an existing notice or contract"
    elif notice.get("non-award-justification"):
        label = "results include a lot with no award"
    elif kind.startswith("can-"):
        label = "contract award or result notice"
    elif kind.startswith("cn-"):
        label = "competition notice"
    elif kind.startswith("pin-"):
        label = "prior information notice"
    else:
        label = "procurement notice"
    return f"{label} ({kind})"


def _records(api, query, fields, limit):
    body = api("ted", ENDPOINT, payload={"query": query, "fields": list(fields), "scope": "ALL",
                                          "page": 1, "limit": limit})
    notices = body["notices"]
    count = body["totalNoticeCount"]
    if (body["timedOut"] is not False or not isinstance(notices, list) or type(count) is not int
            or count < 0 or len(notices) != min(count, limit) or not all(isinstance(n, dict) for n in notices)):
        raise ValueError("Incomplete TED response")
    return notices, count


def _url(notice):
    url = notice["links"]["html"]["ENG"]
    match = NOTICE_URL.fullmatch(url)
    if not match or match[1] != notice["publication-number"]:
        raise ValueError("Notice link and publication number disagree")
    return url


def search(api, query, limit):
    if re.search(r"(?i)\b0x[0-9a-f]{40,64}\b", query):
        raise ValueError("Use a public procurement topic")
    notices, _ = _records(api, f'FT ~ "{query}"', SEARCH_FIELDS, limit)
    hits = []
    for notice in notices:
        titles = _localized(notice.get("notice-title", {}))
        buyers = _localized(notice.get("buyer-name", {}))
        if titles and buyers:
            url = _url(notice)
            published = _date(notice["publication-date"])
            hits.append({"url": url, "title": titles[0][:240],
                         "snippet": f"{published}. {_status(notice)}. Buyer: {buyers[0][:240]}."})
    return sorted(hits, key=lambda hit: (hit["snippet"][:10], hit["url"]), reverse=True)


def read(api, url, number):
    notices, count = _records(api, f"publication-number = {number}", READ_FIELDS, 1)
    if count != 1 or _url(notices[0]) != url:
        raise ValueError("Expected a unique matching notice")
    notice = notices[0]
    buyers = _localized(notice.get("buyer-name", {}))
    lots = _localized(notice.get("description-lot", {}))
    procedure = _localized(notice.get("description-proc", {}))
    descriptions = lots if len(lots) == 1 else procedure or lots
    if not buyers or not descriptions:
        raise ValueError("Missing buyer or procurement description")
    lines = [f"TED notice {number}. Published {_date(notice['publication-date'])}.",
             f"Type: {_status(notice)}. Buyer: {buyers[0][:240].rstrip('.')}."]
    for field, label in [("contract-conclusion-date", "Contract date"),
                         ("deadline-receipt-tender-date-lot", "Tender deadline in this notice")]:
        dates = sorted({_date(v) for v in notice.get(field, [])})
        if dates:
            lines.append(f"{label}: {', '.join(dates[:3])}.")
    excerpt = " ".join(descriptions[0].split()[:25])[:400]
    if excerpt != descriptions[0]:
        excerpt += "…"
    lines.append(f"Description excerpt: {excerpt}")
    return " ".join(lines)
