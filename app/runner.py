from __future__ import annotations

import logging

from .alerts import Alerter, BlockBackoff
from .config import AppConfig, SearchConfig
from .fetcher import BlockedError, FetchError, Fetcher
from .filters import check_listing, needs_detail_page, price_dropped
from .models import Listing
from .notifier import EmailNotifier
from .scraper import build_search_url, parse_detail_description, parse_listings
from .storage import Storage

log = logging.getLogger(__name__)

EMPTY_RUN_ALERT_THRESHOLD = 3
FAILURE_ALERT_THRESHOLD = 3
EMPTY_RUNS_ALERT = "empty-runs"


def looks_like_html(text: str) -> bool:
    head = text[:4096].lower()
    return "<html" in head or "<body" in head or "<!doctype html" in head


class SearchRunner:
    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        fetcher: Fetcher,
        notifier: EmailNotifier,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.storage = storage
        self.fetcher = fetcher
        self.notifier = notifier
        self.dry_run = dry_run
        self.empty_runs: dict[str, int] = {}
        self.failures: dict[str, int] = {}
        self.backoff = BlockBackoff(config.block_backoff_minutes)
        self.alerter = Alerter(config.alerts, storage, notifier, enabled=not dry_run)

    def track_empty_run(self, search: SearchConfig, listing_count: int) -> None:
        self.empty_runs[search.name] = 0 if listing_count else self.empty_runs.get(search.name, 0) + 1
        streaks = [self.empty_runs.get(s.name, 0) for s in self.config.active_searches]
        shortest = min(streaks, default=0)
        if shortest >= EMPTY_RUN_ALERT_THRESHOLD:
            message = (
                f"all {len(streaks)} active search(es) returned 0 listings for at least {shortest} runs "
                "in a row - the site markup or response decoding has probably changed"
            )
            log.error(message)
            self.alerter.trigger(EMPTY_RUNS_ALERT, "no listings found by any search", message)
        elif shortest == 0:
            self.alerter.resolve(
                EMPTY_RUNS_ALERT, "listings are found again", f"[{search.name}] returned listings again."
            )

    def record_failure(self, search: SearchConfig, error: str) -> None:
        self.storage.record_run(search.name, error)
        count = self.failures.get(search.name, 0) + 1
        self.failures[search.name] = count
        if count >= FAILURE_ALERT_THRESHOLD:
            self.alerter.trigger(
                f"failures:{search.name}",
                f"search '{search.name}' failed {count} times in a row",
                f"The search '{search.name}' failed {count} times in a row.\n\nLast error: {error}",
            )

    def record_success(self, search: SearchConfig) -> None:
        self.storage.record_run(search.name)
        self.failures[search.name] = 0
        self.backoff.reset()
        self.alerter.resolve(
            f"failures:{search.name}",
            f"search '{search.name}' works again",
            f"The search '{search.name}' completed successfully again.",
        )

    def collect(self, search: SearchConfig) -> tuple[list[Listing], str]:
        collected: list[Listing] = []
        seen_ids: set[str] = set()
        targets = search.targets
        first_url = build_search_url(search, 1, targets[0][0], targets[0][1])

        for query, url in targets:
            target_url = build_search_url(search, 1, query, url)
            for page in range(1, search.max_pages + 1):
                page_url = build_search_url(search, page, query, url)
                response = self.fetcher.get(page_url, referer=target_url if page > 1 else None)
                html = response.text
                page_listings = parse_listings(html)
                if not page_listings and not looks_like_html(html):
                    log.warning(
                        "[%s] page %d returned no listings and the body does not look like HTML "
                        "(Content-Encoding: %s, Content-Type: %s) - response may not be decoded: %s",
                        search.name,
                        page,
                        response.headers.get("content-encoding", "-"),
                        response.headers.get("content-type", "-"),
                        page_url,
                    )
                log.debug(
                    "[%s] %s page %d -> %d listings",
                    search.name,
                    query or url or "category",
                    page,
                    len(page_listings),
                )
                if not page_listings:
                    break
                for listing in page_listings:
                    if listing.ad_id not in seen_ids:
                        seen_ids.add(listing.ad_id)
                        collected.append(listing)
                if len(page_listings) < 20:
                    break

        return collected, first_url

    def enrich(self, search: SearchConfig, listing: Listing, referer: str) -> bool:
        if not needs_detail_page(listing, search):
            return True
        try:
            listing.detail_description = parse_detail_description(
                self.fetcher.get_html(listing.url, referer=referer)
            )
        except BlockedError:
            raise
        except FetchError as exc:
            log.warning(
                "[%s] detail fetch failed for %s, retrying next run: %s", search.name, listing.ad_id, exc
            )
            return False
        return True

    def run(self, search: SearchConfig) -> int:
        paused = self.backoff.remaining_seconds
        if paused:
            log.info("[%s] skipped, backing off for another %.0f min", search.name, paused / 60)
            return 0
        log.info("[%s] scanning", search.name)
        try:
            return self.scan(search)
        except BlockedError as exc:
            minutes = self.backoff.register_block()
            log.error("[%s] %s - pausing all searches for %d min", search.name, exc, minutes)
            self.record_failure(search, str(exc))
            return 0
        except FetchError as exc:
            log.error("[%s] fetch failed: %s", search.name, exc)
            self.record_failure(search, str(exc))
            return 0

    def scan(self, search: SearchConfig) -> int:
        listings, search_url = self.collect(search)
        self.track_empty_run(search, len(listings))
        seeding = search.seed_on_first_run and not self.storage.is_seeded(search.name)
        matches: list[Listing] = []

        for listing in listings:
            known, previous_price = self.storage.known_price(search.name, listing.ad_id)

            if known and not (search.notify_on_price_drop and price_dropped(listing, previous_price)):
                self.storage.upsert(search.name, listing, notified=False)
                continue

            if not self.enrich(search, listing, search_url):
                continue
            result = check_listing(listing, search)
            if not result:
                log.debug("[%s] skip %s: %s", search.name, listing.title[:50], result.reason)
                self.storage.upsert(search.name, listing, notified=False)
                continue

            if seeding:
                self.storage.upsert(search.name, listing, notified=False)
                continue

            matches.append(listing)
            if len(matches) >= search.max_new_per_run:
                log.warning("[%s] hit max_new_per_run (%d)", search.name, search.max_new_per_run)
                break

        if seeding:
            self.storage.mark_seeded(search.name)
            log.info("[%s] first run: %d listings stored without notification", search.name, len(listings))
            self.record_success(search)
            return 0

        if matches:
            if self.dry_run:
                for listing in matches:
                    log.info("[%s] MATCH %s | %s | %s", search.name, listing.title, listing.price_display, listing.url)
            else:
                try:
                    self.notifier.send_results(search, matches, search_url)
                except Exception as exc:
                    log.exception("[%s] sending mail failed: %s", search.name, exc)
                    self.record_failure(search, f"mail failed: {exc}")
                    return 0
                for listing in matches:
                    self.storage.upsert(search.name, listing, notified=True)

        log.info("[%s] %d listings scanned, %d new matches", search.name, len(listings), len(matches))
        self.record_success(search)
        self.storage.prune(search.name)
        return len(matches)
