from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest

from app import main
from app.alerts import BlockBackoff
from app.config import AlertConfig, AppConfig, KeywordFilter, SearchConfig, SmtpConfig, load_config
from app.fetcher import BlockedError, FetchError, Fetcher
from app.notifier import EmailNotifier
from app.runner import EMPTY_RUN_ALERT_THRESHOLD, FAILURE_ALERT_THRESHOLD, SearchRunner
from app.storage import Storage

FIXTURE = (Path(__file__).parent / "fixtures" / "srp_sample.html").read_text(encoding="utf-8")
DETAIL = '<html><body><p id="viewad-description-text">Mit Garantie und OVP</p></body></html>'
AD_IDS = ["3501632059", "3501613231", "3471570956"]


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    monkeypatch.setattr(Fetcher._request.retry, "sleep", lambda seconds: None)


class RecordingNotifier(EmailNotifier):
    def __init__(self, config: SmtpConfig, fail: bool = False) -> None:
        super().__init__(config)
        self.sent: list[EmailMessage] = []
        self.fail = fail

    def _send(self, message: EmailMessage) -> None:
        if self.fail:
            raise OSError("smtp down")
        self.sent.append(message)

    @property
    def subjects(self) -> list[str]:
        return [message["Subject"] for message in self.sent]


class Site:
    def __init__(self) -> None:
        self.search_status = 200
        self.search_body = FIXTURE
        self.detail_status = 200
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if "/s-anzeige/" in request.url.path:
            return httpx.Response(self.detail_status, text=DETAIL)
        return httpx.Response(self.search_status, text=self.search_body)

    @property
    def detail_requests(self) -> int:
        return sum("/s-anzeige/" in url for url in self.requests)


def make_runner(tmp_path, site, dry_run=True, notifier=None, storage=None, **search_kwargs) -> SearchRunner:
    search_kwargs.setdefault("seed_on_first_run", False)
    config = AppConfig(
        recipients=["me@example.com"],
        smtp=SmtpConfig(host="localhost", from_address="bot@example.org"),
        searches=[SearchConfig(name="Konsolen", query="ps5", **search_kwargs)],
        alerts=AlertConfig(recipients=["ops@example.com"]),
        heartbeat_path=tmp_path / "heartbeat",
    )
    fetcher = Fetcher(user_agent="test", delay_seconds=0, transport=httpx.MockTransport(site))
    return SearchRunner(
        config,
        storage or Storage(tmp_path / "scanner.db"),
        fetcher,
        notifier or RecordingNotifier(config.smtp),
        dry_run=dry_run,
    )


def detail_search() -> dict:
    return dict(fetch_details=True, keywords=KeywordFilter(any_of=["garantie"]))


def test_failed_detail_fetch_keeps_listing_for_next_run(tmp_path):
    site = Site()
    site.detail_status = 404
    runner = make_runner(tmp_path, site, **detail_search())
    search = runner.config.searches[0]

    assert runner.run(search) == 0
    assert not any(runner.storage.known_price(search.name, ad_id)[0] for ad_id in AD_IDS)

    site.detail_status = 200
    assert runner.run(search) == 2


def test_block_during_detail_fetch_stops_run(tmp_path):
    site = Site()
    site.detail_status = 403
    runner = make_runner(tmp_path, site, **detail_search())
    search = runner.config.searches[0]

    assert runner.run(search) == 0
    assert site.detail_requests == 1
    assert not any(runner.storage.known_price(search.name, ad_id)[0] for ad_id in AD_IDS)
    assert runner.backoff.remaining_seconds > 0

    requests_before = len(site.requests)
    assert runner.run(search) == 0
    assert len(site.requests) == requests_before


def test_backoff_doubles_caps_and_resets():
    now = [0.0]
    backoff = BlockBackoff(60, clock=lambda: now[0])
    assert [backoff.register_block() for _ in range(5)] == [60, 120, 240, 360, 360]
    assert backoff.remaining_seconds == 360 * 60
    backoff.reset()
    assert backoff.remaining_seconds == 0
    assert backoff.register_block() == 60


def test_successful_run_resets_backoff(tmp_path):
    site = Site()
    runner = make_runner(tmp_path, site)
    search = runner.config.searches[0]
    runner.backoff.register_block()
    runner.backoff.register_block()
    runner.backoff.until = 0.0

    runner.run(search)
    assert runner.backoff.blocks == 0


def test_run_loop_waits_during_backoff(tmp_path, monkeypatch):
    class PausedRunner:
        backoff = BlockBackoff(60)
        runs = 0

        def run(self, search):
            self.runs += 1

    runner = PausedRunner()
    runner.backoff.register_block()
    config = make_runner(tmp_path, Site()).config
    waits: list[float] = []

    def fake_wait(seconds):
        waits.append(seconds)
        main.shutdown.set()

    monkeypatch.setattr(main.shutdown, "wait", fake_wait)
    try:
        main.run_loop(config, runner)
    finally:
        main.shutdown.clear()

    assert runner.runs == 0
    assert waits == [30.0]


@pytest.mark.parametrize(
    "status, attempts, error",
    [(404, 1, FetchError), (410, 1, FetchError), (500, 3, FetchError), (502, 3, FetchError), (503, 1, BlockedError)],
)
def test_retries_only_server_errors(status, attempts, error):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status)

    with Fetcher(user_agent="test", delay_seconds=0, transport=httpx.MockTransport(handler)) as fetcher:
        with pytest.raises(error):
            fetcher.get("https://www.kleinanzeigen.de/s-anzeige/x/1")
    assert len(calls) == attempts


def test_transport_errors_are_retried():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("down")

    with Fetcher(user_agent="test", delay_seconds=0, transport=httpx.MockTransport(handler)) as fetcher:
        with pytest.raises(FetchError):
            fetcher.get("https://www.kleinanzeigen.de/s-anzeige/x/1")
    assert len(calls) == 3


def test_failure_alert_is_throttled_and_recovers(tmp_path):
    site = Site()
    site.search_status = 404
    runner = make_runner(tmp_path, site, dry_run=False, seed_on_first_run=True)
    search = runner.config.searches[0]
    notifier = runner.notifier

    for _ in range(FAILURE_ALERT_THRESHOLD - 1):
        runner.run(search)
    assert notifier.sent == []

    runner.run(search)
    runner.run(search)
    assert notifier.subjects == ["[Kleinanzeigen] ALERT: search 'Konsolen' failed 3 times in a row"]
    assert notifier.sent[0]["To"] == "ops@example.com"
    assert "HTTP 404" in notifier.sent[0].get_content()

    site.search_status = 200
    runner.run(search)
    assert notifier.subjects[-1] == "[Kleinanzeigen] RECOVERED: search 'Konsolen' works again"

    runner.run(search)
    assert len(notifier.sent) == 2


def test_alert_throttle_survives_restart(tmp_path):
    site = Site()
    site.search_status = 404
    notifier = RecordingNotifier(SmtpConfig(host="localhost"))
    storage = Storage(tmp_path / "scanner.db")

    first = make_runner(tmp_path, site, dry_run=False, notifier=notifier, storage=storage)
    for _ in range(FAILURE_ALERT_THRESHOLD):
        first.run(first.config.searches[0])
    assert len(notifier.sent) == 1

    restarted = make_runner(tmp_path, site, dry_run=False, notifier=notifier, storage=storage)
    for _ in range(FAILURE_ALERT_THRESHOLD):
        restarted.run(restarted.config.searches[0])
    assert len(notifier.sent) == 1

    restarted.alerter.clock = lambda: datetime.now(timezone.utc) + timedelta(hours=13)
    restarted.run(restarted.config.searches[0])
    assert len(notifier.sent) == 2


def test_empty_runs_send_alert(tmp_path):
    site = Site()
    site.search_body = "<!doctype html><html><body>no results</body></html>"
    runner = make_runner(tmp_path, site, dry_run=False)
    search = runner.config.searches[0]

    for _ in range(EMPTY_RUN_ALERT_THRESHOLD + 1):
        runner.run(search)
    assert runner.notifier.subjects == ["[Kleinanzeigen] ALERT: no listings found by any search"]

    site.search_body = FIXTURE
    runner.run(search)
    assert "[Kleinanzeigen] RECOVERED: listings are found again" in runner.notifier.subjects


def test_alert_send_error_does_not_stop_scanner(tmp_path):
    site = Site()
    site.search_status = 404
    notifier = RecordingNotifier(SmtpConfig(host="localhost"), fail=True)
    runner = make_runner(tmp_path, site, dry_run=False, notifier=notifier)
    search = runner.config.searches[0]

    for _ in range(FAILURE_ALERT_THRESHOLD):
        assert runner.run(search) == 0
    assert runner.storage.alert_state("failures:Konsolen") == (None, False)

    notifier.fail = False
    runner.run(search)
    assert len(notifier.sent) == 1


def test_no_alerts_without_recipients_or_in_dry_run(tmp_path):
    site = Site()
    site.search_status = 404
    runner = make_runner(tmp_path, site, dry_run=True)
    for _ in range(FAILURE_ALERT_THRESHOLD):
        runner.run(runner.config.searches[0])
    assert runner.notifier.sent == []


def test_message_id_uses_sender_domain():
    notifier = EmailNotifier(SmtpConfig(host="localhost", user="bot@mail.example.org"))
    assert notifier._build("s", ["a@b.de"], "text")["Message-ID"].endswith("@mail.example.org>")

    fallback = EmailNotifier(SmtpConfig(host="localhost"))
    assert fallback._build("s", ["a@b.de"], "text")["Message-ID"].endswith("@kleinanzeigen-scanner.local>")


def test_alert_config_from_yaml(tmp_path, monkeypatch):
    yaml_text = """
recipients: [me@example.com]
smtp: {host: smtp.example.com, user: bot@example.com}
block_backoff_minutes: 30
alerts:
  recipients: ["${ALERT_TO}"]
  min_interval_hours: 6
searches:
  - name: Bike
    query: fahrrad
"""
    monkeypatch.setenv("CONFIG_YAML", yaml_text)
    monkeypatch.delenv("ALERT_TO", raising=False)
    config = load_config(tmp_path / "missing.yaml")
    assert config.alerts.recipients == []
    assert config.alerts.min_interval_hours == 6
    assert config.block_backoff_minutes == 30

    monkeypatch.setenv("ALERT_TO", "ops@example.com")
    assert load_config(tmp_path / "missing.yaml").alerts.recipients == ["ops@example.com"]


def test_config_without_alerts_keeps_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "CONFIG_YAML",
        "recipients: [me@example.com]\nsmtp: {host: smtp.example.com}\nsearches: [{name: Bike, query: fahrrad}]\n",
    )
    config = load_config(tmp_path / "missing.yaml")
    assert config.alerts.recipients == []
    assert config.block_backoff_minutes == 60
