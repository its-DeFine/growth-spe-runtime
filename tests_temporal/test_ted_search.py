"""The public result fields below were read from TED on 2 December 2026."""

import json

import httpx
import pytest
from test_public_search import transport

from spe_runtime.v2 import public_search, ted_search

NUMBER = "397413-2025"
URL = "https://ted.europa.eu/en/notice/-/detail/" + NUMBER
EXCERPT = ("Subtitulado automático en directo de programas informativos de los centros territoriales "
           "que emiten en castellano.")
BUYER = "Dirección de Compras de la Corporación de Radio y Televisión Española S.A."
# Minimal public projection of an actual notice, with one source-language lot and uppercase link language.
NOTICE = {"publication-number": NUMBER, "publication-date": "2025-06-19+02:00", "notice-type": "can-modif",
          "buyer-name": {"spa": [BUYER]}, "notice-title": {"spa": "España – Servicios de interpretación"},
          "contract-conclusion-date": ["2024-08-14+02:00"], "description-lot": {"spa": [EXCERPT]},
          "links": {"html": {"ENG": URL}}}


def response(*notices, count=None, timed_out=False):
    return {"notices": list(notices), "totalNoticeCount": len(notices) if count is None else count,
            "iterationNextToken": None, "timedOut": timed_out}


def test_public_ted_search_then_refetch_exact_notice(monkeypatch):
    requests = []

    def handle(request):
        assert str(request.url) == ted_search.ENDPOINT and request.method == "POST"
        assert not ({"authorization", "cookie", "proxy-authorization"} & set(request.headers))
        body = json.loads(request.content)
        assert body["scope"] == "ALL" and body["page"] == 1
        requests.append(body)
        notice = {k: v for k, v in NOTICE.items() if k in body["fields"]}
        return httpx.Response(200, json=response(notice))

    transport(monkeypatch, handle)
    [hit] = public_search.search_public("ted", "subtitulado automático en directo")
    assert hit["url"] == URL and BUYER in hit["snippet"] and EXCERPT not in hit["snippet"]
    result = public_search.read_discovery_lead({**hit, "snippet": "Index claim must never count as a read"})
    assert result["source_kind"] == "ted_notice" and result["status"] == "read"
    assert result["url"] == URL and result["reason"] == ""
    assert all(s in result["text"] for s in (NUMBER, BUYER, "2025-06-19", "2024-08-14", "change", EXCERPT))
    assert "Index claim" not in result["text"]
    assert [b["query"] for b in requests] == ['FT ~ "subtitulado automático en directo"',
                                               "publication-number = 397413-2025"]
    assert [b["limit"] for b in requests] == [5, 1]
    assert "description-lot" not in requests[0]["fields"] and "description-lot" in requests[1]["fields"]


def test_ted_rejects_unverified_and_incomplete_records(monkeypatch):
    replies = iter([response(), response(NOTICE, count=2), response(NOTICE, timed_out=True),
                    response({**NOTICE, "publication-number": "397414-2025"}),
                    response({**NOTICE, "links": {"html": {"ENG": URL.replace("ted.", "other.")}}}),
                    response({**NOTICE, "publication-date": "2025-02-31Z"}),
                    response({**NOTICE, "description-lot": {}}),
                    response({**NOTICE, "buyer-name": {}}), response({**NOTICE, "notice-type": ""})])
    transport(monkeypatch, lambda req: httpx.Response(200, json=next(replies)))
    for _ in range(9):
        result = public_search.read_discovery_lead({"url": URL, "snippet": "Not source text"})
        assert result["status"] == "unavailable" and result["text"] == "" and result["reason"]
    assert next(replies, None) is None


def test_ted_competition_and_results_do_not_claim_current_demand(monkeypatch):
    # The competition for the same RTVE service, 227175-2024, used Z dates and a tender deadline.
    number = "227175-2024"
    url = URL.replace(NUMBER, number)
    competition = {**NOTICE, "publication-number": number, "publication-date": "2024-04-17Z",
                   "notice-type": "cn-standard", "links": {"html": {"ENG": url}},
                   "deadline-receipt-tender-date-lot": ["2024-05-20Z"]}
    del competition["contract-conclusion-date"]
    result_notice = {**competition, "notice-type": "can-standard"}
    replies = iter([competition, result_notice, {**result_notice, "non-award-justification": ["none"]}])
    transport(monkeypatch, lambda req: httpx.Response(200, json=response(next(replies))))
    for label in ("competition notice", "award or result notice", "lot with no award"):
        text = public_search.read_discovery_lead({"url": url})["text"]
        assert label in text and "Tender deadline in this notice: 2024-05-20" in text
        assert "open" not in text and "paid" not in text


def test_ted_bounds_excerpt_and_ignores_contact_fields(monkeypatch):
    address = "contact@example.org"
    phone = "+34 123 456 789"
    private_fields = {**NOTICE, "organisation-email-buyer": [address], "organisation-tel-buyer": [phone],
                      "description-lot": {"spa": [f"Caption service. {address} {phone} " + "word " * 40 + "End."]}}
    transport(monkeypatch, lambda req: httpx.Response(200, json=response(private_fields)))
    text = public_search.read_discovery_lead({"url": URL})["text"]
    assert text and address not in text and phone not in text and "End." not in text and text.endswith("…")
    assert len(text) <= public_search.MAX_SOURCE_TEXT and text.count("word") <= 25


def test_ted_zero_search_and_invalid_inputs(monkeypatch):
    seen = []

    def empty(request):
        seen.append(request)
        return httpx.Response(200, json=response())

    transport(monkeypatch, empty)
    assert public_search.search_public("ted", "captioning") == []
    for query in ['caption" OR FT ~ "other', "https://example.org", "0x" + "a" * 40]:
        with pytest.raises((ValueError, public_search.PublicSearchError)):
            public_search.search_public("ted", query)
    for url in (URL + "?token=bad", URL.replace("ted.", "other."), URL + "/other", URL.replace(NUMBER, "000-2000")):
        assert public_search.read_discovery_lead({"url": url})["status"] == "unavailable"
    assert len(seen) == 1
