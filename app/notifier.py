from __future__ import annotations

import html
import logging
import smtplib
import ssl
from collections import Counter
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Iterable, Optional

from .config import HighlightRule, SearchConfig, SmtpConfig
from .insights import UnitPrice, estimate_unit_price, matching_labels
from .models import Listing

log = logging.getLogger(__name__)

FALLBACK_MSGID_DOMAIN = "kleinanzeigen-scanner.local"


def message_id_domain(address: str) -> str:
    _, at, domain = address.rpartition("@")
    return domain if at and domain else FALLBACK_MSGID_DOMAIN


@dataclass
class MailEntry:
    listing: Listing
    labels: list[HighlightRule]
    unit_price: Optional[UnitPrice]

    @property
    def is_highlighted(self) -> bool:
        return any(not label.dim for label in self.labels)


def prepare_entries(search: SearchConfig, listings: list[Listing]) -> list[MailEntry]:
    entries = [
        MailEntry(listing, matching_labels(listing, search.highlight), estimate_unit_price(listing))
        for listing in listings
    ]
    return sorted(entries, key=lambda entry: not entry.is_highlighted)


def build_subject(search: SearchConfig, entries: list[MailEntry]) -> str:
    counts = Counter(label.label for entry in entries for label in entry.labels if not label.dim)
    summary = ", ".join(
        f"{counts[rule.label]}× {rule.label}" for rule in search.highlight if counts[rule.label]
    )
    suffix = f" ({summary})" if summary else ""
    return f"[Kleinanzeigen] {len(entries)} new matches{suffix} – {search.name}"


def _badge(label: HighlightRule) -> str:
    colors = "background:#f3f4f6;color:#9ca3af" if label.dim else "background:#fef3c7;color:#92400e"
    return (
        f'<span style="display:inline-block;margin:0 4px 4px 0;padding:2px 8px;border-radius:10px;'
        f'font-size:11px;font-weight:600;{colors}">{html.escape(label.label)}</span>'
    )


def _text_badge(label: HighlightRule) -> str:
    return f"({label.label})" if label.dim else f"[{label.label}]"


def _card(entry: MailEntry) -> str:
    listing = entry.listing
    title = html.escape(listing.title)
    url = html.escape(listing.url, quote=True)
    price = html.escape(listing.price_display)
    location = html.escape(listing.location)
    posted = html.escape(listing.posted_text)
    description = html.escape((listing.description or listing.detail_description)[:280])
    image = (
        f'<img src="{html.escape(listing.image_url, quote=True)}" width="120" '
        f'style="border-radius:6px;display:block;object-fit:cover" alt="">'
        if listing.image_url.startswith("http")
        else ""
    )
    meta = " &middot; ".join(part for part in (location, posted) if part)
    badges = (
        f'<div style="margin-bottom:6px">{"".join(_badge(label) for label in entry.labels)}</div>'
        if entry.labels
        else ""
    )
    unit_price = (
        f'<div style="margin:-2px 0 6px;font-size:12px;color:#6b7280">{html.escape(entry.unit_price.display)}</div>'
        if entry.unit_price
        else ""
    )
    return f"""
      <tr>
        <td style="padding:12px 0;border-bottom:1px solid #e5e7eb;vertical-align:top;width:132px">{image}</td>
        <td style="padding:12px 0 12px 12px;border-bottom:1px solid #e5e7eb;vertical-align:top">
          {badges}<a href="{url}" style="font-size:16px;font-weight:600;color:#1f2937;text-decoration:none">{title}</a>
          <div style="margin:6px 0;font-size:18px;font-weight:700;color:#047857">{price}</div>
          {unit_price}
          <div style="font-size:12px;color:#6b7280">{meta}</div>
          <div style="margin-top:6px;font-size:13px;color:#4b5563;line-height:1.45">{description}</div>
          <a href="{url}" style="display:inline-block;margin-top:10px;padding:7px 14px;background:#1f6feb;
             color:#ffffff;border-radius:6px;font-size:13px;text-decoration:none">Open listing</a>
        </td>
      </tr>"""


def render_html(search: SearchConfig, entries: list[MailEntry], search_url: str) -> str:
    rows = "".join(_card(entry) for entry in entries)
    return f"""<!doctype html>
<html lang="en"><body style="margin:0;padding:24px;background:#f3f4f6;
  font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif">
  <table role="presentation" width="100%" style="max-width:640px;margin:0 auto;background:#ffffff;
    border-radius:10px;padding:24px;border-collapse:collapse">
    <tr><td>
      <div style="font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:#6b7280">Kleinanzeigen Scanner</div>
      <h1 style="margin:6px 0 2px;font-size:20px;color:#111827">{html.escape(search.name)}</h1>
      <div style="font-size:13px;color:#6b7280">{len(entries)} new matches</div>
    </td></tr>
    <tr><td><table role="presentation" width="100%" style="border-collapse:collapse">{rows}</table></td></tr>
    <tr><td style="padding-top:18px;font-size:12px;color:#9ca3af">
      <a href="{html.escape(search_url, quote=True)}" style="color:#6b7280">Open search in browser</a>
    </td></tr>
  </table>
</body></html>"""


def render_text(search: SearchConfig, entries: list[MailEntry]) -> str:
    lines = [f"{search.name}: {len(entries)} new matches", ""]
    for entry in entries:
        listing = entry.listing
        lines.append(listing.title)
        if entry.labels:
            lines.append("  " + " ".join(_text_badge(label) for label in entry.labels))
        lines.append(f"  {listing.price_display}")
        if entry.unit_price:
            lines.append(f"  {entry.unit_price.display}")
        lines += [
            f"  {listing.location} {listing.posted_text}".strip(),
            f"  {listing.url}",
            "",
        ]
    return "\n".join(lines)


class EmailNotifier:
    def __init__(self, config: SmtpConfig) -> None:
        self.config = config

    def _send(self, message: EmailMessage) -> None:
        cfg = self.config
        if not cfg.host:
            raise RuntimeError("SMTP host is not configured (check SMTP_HOST or smtp.host)")
        if not cfg.from_address:
            raise RuntimeError("SMTP sender is not configured (check SMTP_FROM or smtp.from_address)")
        context = ssl.create_default_context()
        if cfg.security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=30, context=context)
        else:
            server = smtplib.SMTP(cfg.host, cfg.port, timeout=30)
        with server:
            server.ehlo()
            if cfg.security == "starttls":
                server.starttls(context=context)
                server.ehlo()
            if cfg.user:
                server.login(cfg.user, cfg.password)
            server.send_message(message)

    def _build(
        self, subject: str, recipients: Iterable[str], text: str, html_body: Optional[str] = None
    ) -> EmailMessage:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = formataddr((self.config.from_name, self.config.from_address))
        message["To"] = ", ".join(recipients)
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=message_id_domain(self.config.from_address))
        message.set_content(text)
        if html_body:
            message.add_alternative(html_body, subtype="html")
        return message

    def send_results(self, search: SearchConfig, listings: list[Listing], search_url: str) -> None:
        if not listings:
            return
        entries = prepare_entries(search, listings)
        message = self._build(
            build_subject(search, entries),
            search.recipients,
            render_text(search, entries),
            render_html(search, entries, search_url),
        )
        self._send(message)
        log.info("mail sent to %s (%d listings)", ", ".join(search.recipients), len(listings))

    def send_alert(self, recipients: list[str], subject: str, body: str) -> None:
        self._send(self._build(subject, recipients, body))
        log.info("alert mail sent to %s: %s", ", ".join(recipients), subject)

    def send_test(self, recipients: list[str]) -> None:
        message = self._build(
            "[Kleinanzeigen] Test mail",
            recipients,
            "SMTP configuration works.",
            "<p style='font-family:sans-serif'>SMTP configuration works. ✅</p>",
        )
        self._send(message)
        log.info("test mail sent to %s", ", ".join(recipients))
