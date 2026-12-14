import pytest

from app.config import HighlightRule, KeywordFilter, SearchConfig
from app.filters import check_listing, needs_detail_page
from app.insights import estimate_unit_price, matching_labels
from app.models import Listing, PriceType
from app.notifier import build_subject, prepare_entries, render_html, render_text


def make_search(**kwargs) -> SearchConfig:
    kwargs.setdefault("name", "Airbrush-Farben")
    kwargs.setdefault("query", "airbrush farbe")
    kwargs.setdefault("recipients", ["a@b.de"])
    return SearchConfig(**kwargs)


def make_listing(**kwargs) -> Listing:
    base = dict(
        ad_id="1",
        title="Schmincke Aero Color Set",
        url="https://www.kleinanzeigen.de/s-anzeige/x/1",
        price=30,
        price_type=PriceType.NEGOTIABLE,
        price_text="30 € VB",
        description="",
    )
    base.update(kwargs)
    return Listing(**base)


HIGHLIGHTS = [
    HighlightRule(label="Priorität", any_of=["fluo", "perlmutt", "wicked detail"]),
    HighlightRule(label="frostfrei/gut verpackt", any_of=["frostfrei", "gut verpackt"]),
    HighlightRule(label="schon vorhanden", any_of=["payne's grey", "4011"], dim=True),
]


def test_title_none_of_ignores_description():
    search = make_search(keywords=KeywordFilter(title_none_of=["pistole", "düse"]))
    listing = make_listing(description="Passend für Airbrush-Pistole / 0,3er Düse")
    assert check_listing(listing, search)

    blocked = check_listing(make_listing(title="Airbrush Pistole 0,3er Düse"), search)
    assert not blocked
    assert blocked.reason == "blocked title term(s): pistole, düse"


def test_title_any_of_checks_only_title():
    search = make_search(keywords=KeywordFilter(title_any_of=["Aero Color", "createx"]))
    assert check_listing(make_listing(), search)

    result = check_listing(make_listing(title="Konvolut Farben", description="Createx Illu-Color"), search)
    assert not result
    assert result.reason == "none of the optional title terms found"


def test_title_filters_use_normalize():
    search = make_search(keywords=KeywordFilter(title_none_of=["DÜSE"]))
    assert not check_listing(make_listing(title="Ersatz duese  0,3"), search)


def test_title_filters_combine_with_full_text_filters():
    search = make_search(keywords=KeywordFilter(title_any_of=["aero color"], none_of=["defekt"]))
    assert not check_listing(make_listing(description="eine Flasche defekt"), search)


def test_title_only_filters_do_not_need_detail_page():
    search = make_search(fetch_details=True, keywords=KeywordFilter(title_none_of=["pistole"]))
    assert not needs_detail_page(make_listing(), search)
    assert needs_detail_page(make_listing(), make_search(fetch_details=True, highlight=HIGHLIGHTS))


def test_existing_keyword_config_still_loads():
    keywords = KeywordFilter(all_of=["ps5"], none_of=["defekt"])
    assert keywords.is_active
    assert keywords.title_any_of == [] and keywords.title_none_of == []
    assert make_search().highlight == [] and make_search().max_unit_price is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Verkaufe Farben je 4 €", 4),
        ("je 4,50€", 4.5),
        ("Preis je € 3", 3),
        ("3 € pro Flasche", 3),
        ("3,50 EUR pro Flasche", 3.5),
        ("2 Euro pro Stück", 2),
        ("5€/Stk", 5),
        ("4 € / Stk.", 4),
        ("4,- € pro Fl.", 4),
        ("pro Flasche 3 €", 3),
        ("Stückpreis: 2,80 EUR", 2.8),
        ("EUR 6 je Flasche", 6),
    ],
)
def test_stated_unit_price(text, expected):
    unit_price = estimate_unit_price(make_listing(price=1, price_text="1 €", description=text))
    assert unit_price is not None
    assert unit_price.certain
    assert unit_price.low == pytest.approx(expected)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("12 Flaschen für 30 €", 2.5),
        ("10 Stück zusammen 25,00 EUR", 2.5),
        ("8 Fl. insgesamt für € 20", 2.5),
    ],
)
def test_bundle_unit_price(text, expected):
    unit_price = estimate_unit_price(make_listing(price=1, price_text="1 €", description=text))
    assert unit_price is not None
    assert unit_price.certain
    assert unit_price.low == pytest.approx(expected)


def test_listing_price_divided_by_quantity_is_uncertain():
    unit_price = estimate_unit_price(make_listing(price=30, description="Set mit 12 Flaschen, 60 ml"))
    assert unit_price is not None
    assert not unit_price.certain
    assert unit_price.low == pytest.approx(2.5)
    assert unit_price.display == "≈ 2.50 €/unit (estimated)"


def test_stated_price_preferred_over_listing_price():
    listing = make_listing(price=40, description="10 Flaschen, je 3 €, Fluo je 5 €")
    unit_price = estimate_unit_price(listing)
    assert (unit_price.low, unit_price.high) == (3, 5)
    assert unit_price.display == "≈ 3–5 €/unit (estimated)"


def test_shipping_price_is_not_a_unit_price():
    listing = make_listing(price=20, price_text="20 €", description="10 Flaschen Createx, Versand je 5 €")
    unit_price = estimate_unit_price(listing)
    assert unit_price is not None
    assert not unit_price.certain
    assert unit_price.low == pytest.approx(2)
    assert check_listing(listing, make_search(max_unit_price=4))


def test_shipping_does_not_hide_real_unit_price():
    unit_price = estimate_unit_price(make_listing(description="je 3,50 €, Versand 4,99 €"))
    assert unit_price.certain
    assert (unit_price.low, unit_price.high) == (3.5, 3.5)


def test_shipping_bundle_is_ignored():
    listing = make_listing(price=None, price_type=PriceType.NONE, price_text="", description="Porto: 2 Stück für 9 €")
    assert estimate_unit_price(listing) is None


def test_quantity_with_volume():
    unit_price = estimate_unit_price(make_listing(price=15, price_text="15 €", description="3x 60ml Createx"))
    assert unit_price is not None
    assert not unit_price.certain
    assert unit_price.low == pytest.approx(5)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(description="Schöne Farben, kaum benutzt"),
        dict(price=1, price_text="1 €", description="12 Flaschen"),
        dict(price=None, price_type=PriceType.NONE, price_text="", description="12 Flaschen"),
        dict(description="Format 60 x 40 cm"),
        dict(description="Leinwand 30x40 cm"),
        dict(description="1.200 € Neupreis, Düse 0,3 mm"),
        dict(description="Flaschen je 60 ml"),
    ],
)
def test_no_unit_price_without_evidence(kwargs):
    assert estimate_unit_price(make_listing(**kwargs)) is None


def test_max_unit_price_only_rejects_certain_prices():
    search = make_search(max_unit_price=4)
    expensive = check_listing(make_listing(description="je 6 €"), search)
    assert not expensive
    assert expensive.reason == "unit price 6 above maximum 4"
    assert check_listing(make_listing(description="je 3,50 €"), search)
    assert check_listing(make_listing(price=80, description="12 Flaschen"), search)
    assert check_listing(make_listing(description="Preis auf Anfrage"), search)


def test_matching_labels_use_full_text():
    listing = make_listing(description="Fluo Yellow, Payne's Grey, alles FROSTFREI gelagert")
    labels = [rule.label for rule in matching_labels(listing, HIGHLIGHTS)]
    assert labels == ["Priorität", "frostfrei/gut verpackt", "schon vorhanden"]


def test_highlighted_entries_first_and_subject_counts():
    search = make_search(highlight=HIGHLIGHTS)
    listings = [
        make_listing(ad_id="1", title="Revell Email", description="Payne's Grey"),
        make_listing(ad_id="2", title="Createx Set"),
        make_listing(ad_id="3", title="Aero Color Perlmutt", description="gut verpackt, je 4 €"),
    ]
    entries = prepare_entries(search, listings)
    assert [e.listing.ad_id for e in entries] == ["3", "1", "2"]
    assert build_subject(search, entries) == (
        "[Kleinanzeigen] 3 new matches (1× Priorität, 1× frostfrei/gut verpackt) – Airbrush-Farben"
    )


def test_subject_without_highlights_unchanged():
    search = make_search(highlight=HIGHLIGHTS)
    entries = prepare_entries(search, [make_listing(description="Payne's Grey")])
    assert build_subject(search, entries) == "[Kleinanzeigen] 1 new matches – Airbrush-Farben"


def test_mail_shows_badges_and_unit_price():
    search = make_search(highlight=HIGHLIGHTS)
    entries = prepare_entries(search, [make_listing(description="Fluo, 4011, je 4 €")])

    text = render_text(search, entries)
    assert "[Priorität] (schon vorhanden)" in text
    assert "≈ 4 €/unit (estimated)" in text

    body = render_html(search, entries, "https://example.com")
    assert "Priorität" in body and "schon vorhanden" in body
    assert "color:#9ca3af\">schon vorhanden" in body
    assert "≈ 4 €/unit (estimated)" in body


def test_highlight_from_yaml(monkeypatch, tmp_path):
    from app.config import load_config

    monkeypatch.setenv(
        "CONFIG_YAML",
        """
recipients: [me@example.com]
smtp: {host: smtp.example.com, user: bot@example.com}
searches:
  - name: Airbrush-Farben
    query: airbrush farbe
    max_unit_price: 5
    keywords:
      title_none_of: [pistole, kompressor]
    highlight:
      - label: Priorität
        any_of: [fluo, neon]
      - label: schon vorhanden
        any_of: ["4011"]
        dim: true
""",
    )
    search = load_config(tmp_path / "missing.yaml").searches[0]
    assert search.keywords.title_none_of == ["pistole", "kompressor"]
    assert [rule.dim for rule in search.highlight] == [False, True]
    assert search.max_unit_price == 5
