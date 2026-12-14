from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .config import HighlightRule
from .models import Listing, PriceType
from .scraper import normalize

_NUMBER = r"(?<![\d.,])\d{1,4}(?:[.,]\d{1,2})?(?![\d]|[.,]\d)"
_CURRENCY = r"(?:€|eur(?:o)?\b)"
_PRICE = rf"(?:{_CURRENCY}\s*({_NUMBER})|({_NUMBER})(?:\s*,-+)?\s*{_CURRENCY})"
_UNIT = r"(?:fläschchen|flaschen|flasche|farben|farbe|stück|stueck|stck|stk|fl|st)\b\.?"
_VOLUME = r"\d+(?:[.,]\d+)?\s*(?:ml|l|oz)\b"
_QUANTITY = rf"(?<![\d.,])(\d{{1,3}})\s*(?:{_UNIT}|[x×](?=\s*{_VOLUME}|(?!\s*\d)(?![a-zäöüß])))"
_BUNDLE_LINK = r"\s*,?\s*(?:(?:zusammen|insgesamt|komplett|gesamt)(?:\s+(?:für|zu))?|für|zu)\s*"

_STATED_PATTERNS = [
    re.compile(rf"(?:\bje|à)\s*{_PRICE}"),
    re.compile(rf"{_PRICE}\s*(?:pro|je|/)\s*{_UNIT}"),
    re.compile(rf"(?:\bpro|\bje|/)\s*{_UNIT}\s*:?\s*{_PRICE}"),
    re.compile(rf"stückpreis\s*:?\s*{_PRICE}"),
]
_BUNDLE_PATTERN = re.compile(rf"{_QUANTITY}{_BUNDLE_LINK}{_PRICE}")
_QUANTITY_PATTERN = re.compile(_QUANTITY)
_SHIPPING_PATTERN = re.compile(r"versand|porto|shipping|dhl|hermes|päckchen|paket")
SHIPPING_LOOKBEHIND = 20

MIN_QUANTITY = 2
MAX_QUANTITY = 200
PLACEHOLDER_PRICE = 1


@dataclass(frozen=True)
class UnitPrice:
    low: float
    high: float
    certain: bool

    @property
    def display(self) -> str:
        if self.low == self.high:
            return f"≈ {format_euro(self.low)} €/unit (estimated)"
        return f"≈ {format_euro(self.low)}–{format_euro(self.high)} €/unit (estimated)"


def format_euro(value: float) -> str:
    return f"{value:.0f}" if value == round(value) else f"{value:.2f}"


def _to_float(number: str) -> float:
    return float(number.replace(",", "."))


def _price_groups(match: re.Match[str]) -> list[str]:
    return [group for group in match.groups() if group]


def _unit_text(listing: Listing) -> str:
    return re.sub(r"\s+", " ", " ".join([listing.title, listing.description, listing.detail_description]).lower())


def _is_shipping(text: str, match: re.Match[str]) -> bool:
    return bool(_SHIPPING_PATTERN.search(text[max(0, match.start() - SHIPPING_LOOKBEHIND) : match.start()]))


def _quantities(text: str) -> list[int]:
    found = [int(match.group(1)) for match in _QUANTITY_PATTERN.finditer(text)]
    return [q for q in found if MIN_QUANTITY <= q <= MAX_QUANTITY]


def _range(values: list[float], certain: bool) -> UnitPrice:
    return UnitPrice(low=min(values), high=max(values), certain=certain)


def estimate_unit_price(listing: Listing) -> Optional[UnitPrice]:
    text = _unit_text(listing)

    stated = [
        _to_float(_price_groups(match)[0])
        for pattern in _STATED_PATTERNS
        for match in pattern.finditer(text)
        if not _is_shipping(text, match)
    ]
    stated = [value for value in stated if value > 0]
    if stated:
        return _range(stated, certain=True)

    bundles = []
    for match in _BUNDLE_PATTERN.finditer(text):
        if _is_shipping(text, match):
            continue
        quantity, price = _price_groups(match)
        if MIN_QUANTITY <= int(quantity) <= MAX_QUANTITY:
            bundles.append(_to_float(price) / int(quantity))
    if bundles:
        return _range(bundles, certain=True)

    quantities = _quantities(text)
    if (
        quantities
        and listing.price is not None
        and listing.price > PLACEHOLDER_PRICE
        and listing.price_type is not PriceType.FREE
    ):
        return _range([listing.price / max(quantities)], certain=False)
    return None


def matching_labels(listing: Listing, rules: list[HighlightRule]) -> list[HighlightRule]:
    haystack = normalize(listing.searchable_text)
    return [rule for rule in rules if any(normalize(term) in haystack for term in rule.any_of)]
