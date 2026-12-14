import logging
from pathlib import Path

import brotli
import httpx

from app.config import AppConfig, SearchConfig, SmtpConfig
from app.fetcher import Fetcher
from app.notifier import EmailNotifier
from app.runner import EMPTY_RUN_ALERT_THRESHOLD, SearchRunner, looks_like_html
from app.storage import Storage

FIXTURE = (Path(__file__).parent / "fixtures" / "srp_sample.html").read_text(encoding="utf-8")


def make_fetcher(handler) -> Fetcher:
    return Fetcher(user_agent="test", delay_seconds=0, transport=httpx.MockTransport(handler))


def make_runner(tmp_path: Path, fetcher: Fetcher) -> SearchRunner:
    config = AppConfig(
        recipients=["test@example.com"],
        smtp=SmtpConfig(host="localhost"),
        searches=[SearchConfig(name="Bike", query="fahrrad")],
    )
    return SearchRunner(config, Storage(tmp_path / "scanner.db"), fetcher, EmailNotifier(config.smtp), dry_run=True)


def test_fetcher_decodes_brotli_response():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "br" in request.headers["accept-encoding"]
        return httpx.Response(
            200,
            headers={"content-encoding": "br", "content-type": "text/html; charset=utf-8"},
            content=brotli.compress(FIXTURE.encode("utf-8")),
        )

    with make_fetcher(handler) as fetcher:
        assert fetcher.get_html("https://www.kleinanzeigen.de/s-fahrrad/k0") == FIXTURE


def test_looks_like_html():
    page = f"<!DOCTYPE html><html><body>{FIXTURE}</body></html>"
    assert looks_like_html(page)
    assert not looks_like_html(brotli.compress(page.encode("utf-8")).decode("latin-1"))


def test_runner_warns_on_undecoded_response(tmp_path, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-encoding": "zstd-unknown", "content-type": "text/html"},
            content=b"\x8b\x00\x80binary garbage",
        )

    with make_fetcher(handler) as fetcher:
        runner = make_runner(tmp_path, fetcher)
        search = runner.config.searches[0]
        with caplog.at_level(logging.WARNING, logger="app.runner"):
            for _ in range(EMPTY_RUN_ALERT_THRESHOLD):
                runner.run(search)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "does not look like HTML" in r.message]
    assert warnings
    assert "zstd-unknown" in warnings[0].message
    alerts = [r for r in caplog.records if r.levelno == logging.ERROR and "0 listings" in r.message]
    assert len(alerts) == 1


def test_empty_streak_resets_after_listings(tmp_path):
    with make_fetcher(lambda request: httpx.Response(200, text=FIXTURE)) as fetcher:
        runner = make_runner(tmp_path, fetcher)
        search = runner.config.searches[0]
        runner.empty_runs[search.name] = 5
        runner.run(search)
        assert runner.empty_runs[search.name] == 0
