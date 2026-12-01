"""Exercise both report formats on a complete recorded Temporal cycle."""

import asyncio
import json
import os
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path

import pytest
from conftest import LAB

from spe_runtime.contracts import digest
from spe_runtime.v2.run_report import RunReports, render, safe_url


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs)["href"])


def test_reports_do_not_execute_source_markup_or_expose_link_parameters():
    text = '<img src=x onerror=alert(1)> [external](javascript:alert(1))'
    target = safe_url("https://source.example/fact?access=recorded")
    assert target == "https://source.example/fact"
    assert safe_url("https://claim:private@source.example/fact") is None  # pragma: allowlist secret - synthetic URL userinfo
    assert safe_url("javascript:alert(1)") is None
    sections = [("Reviewer verdict", [(text, [("Source", target)])], [])]
    html = render("run", sections, html=True)
    links = Links()
    links.feed(html)
    assert links.links == ["https://source.example/fact"]
    assert "<img" not in html and "&lt;img" in html
    markdown = render("run", sections, html=False)
    assert r"\[external\]\(javascript:alert\(1\)\)" in markdown and "<img" not in markdown


@pytest.mark.skipif(not LAB, reason="shared Temporal lab assets are not installed")
def test_full_fixture_run_writes_draft_and_completed_reports(tmp_path, monkeypatch):
    from conftest import CLONE, SHARED
    from contracts import STAGES
    from support import approval, local_server, review_at, set_run_env, start_cycle
    from test_b2_recovery import process

    report_base = Path(os.environ.get("SPE_REPORT_EVIDENCE", str(tmp_path / "reports")))
    set_run_env(tmp_path)
    monkeypatch.setenv("SPE_AB_REPORT_DIR", str(report_base))
    monkeypatch.setenv("SPE_AB_PHOENIX_UI", "https://phoenix.example/projects/U1BF")
    monkeypatch.setenv("SPE_AB_TEMPORAL_UI", "http://localhost:8233")
    environ = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (CLONE / "src", SHARED)))}

    async def scenario():
        import sys

        async with local_server(tmp_path, port=7233) as env:
            queue = "b2-run-reports"
            async with process(
                sys.executable, str(CLONE / "ab_worker.py"), "--address", "127.0.0.1:7233",
                "--task-queue", queue, "--version", "2", env=environ, log=tmp_path / "report-worker.log",
            ):
                full = await start_cycle(env.client, queue)
                folder = RunReports(report_base).path / digest(full.id)
                for index, stage in enumerate(STAGES):
                    gate = await asyncio.wait_for(
                        review_at(full, stage, rpc_timeout=timedelta(seconds=15)), timeout=40,
                    )
                    draft = (folder / "report.md").read_text()
                    assert "approve, reject or request a change" in draft
                    assert "Decision reference" in draft
                    await full.signal("review", approval(gate, index))
                result = await asyncio.wait_for(full.result(), timeout=30)
                assert set(result["committed"]) == set(STAGES)
                state = json.loads((folder / "stages.json").read_text())
                assert {row["decision"] for row in state.values()} == {"approve"}
                assert len(state["knowledge"]["facts"]) >= 1
                assert state["knowledge"]["parent"] and state["knowledge"]["gaps"]
                assert all(row["reviewer"] and row["scores"] for row in state.values())
                assert state["opportunity"]["opportunities"][0]["owner"] == "operator"
                assert state["plan"]["plans"][0]["cost"] == "4"

                html = (folder / "report.html").read_text()
                md = (folder / "report.md").read_text()
                for heading in ("What changed", "Livepeer", "Technology", "Market and competitors", "SPE",
                                "Open gaps", "Reviewer verdict", "Opportunities", "Plans", "Scores",
                                "Phoenix trace", "Temporal timeline", "Owner’s decision"):
                    assert heading in html and heading in md
                links = Links()
                links.feed(html)
                traces = {url for url in links.links if url.startswith("https://phoenix.example/")}
                timeline = [url for url in links.links if url.startswith("http://localhost:8233/")]
                assert len(traces) == 1 and len(timeline) == 3
                assert all(full.id in url and url.endswith("/history") for url in timeline)
                for forbidden in ("test-hmac-sha256", "signature", "envelope", "cost gate"):
                    assert forbidden not in md

                quiet = await start_cycle(env.client, queue, day="quiet")
                result = await asyncio.wait_for(quiet.result(), timeout=30)
                assert result["day_route"] == "quiet_day"
                quiet_file = report_base / digest(quiet.id) / "report.md"
                assert "No draft edition. Route: quiet day." in quiet_file.read_text()
                print(f"Recorded reports: {folder} and {quiet_file.parent}")

    asyncio.run(scenario())
