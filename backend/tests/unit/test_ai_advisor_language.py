"""The AI Cost Advisor answers in the language the UI is in, regional codes included.

The advisor builds its system prompt with "You MUST respond ONLY in <language>". The
language came from a table keyed by base codes (``pt``, ``es``, ``en``...), looked up
with the raw ``locale`` the client sends. The UI sends ``i18next.language``, which for a
Brazilian reader is ``pt-BR``, so the lookup missed and the prompt demanded English:
a person reading the interface in Portuguese got every answer in English. The same
happened for es-MX, es-CL, es-CO, en-US and zh-HK, the other regional codes the UI offers.

These cases pin the rule: a regional variety the product ships is named as such, any other
region answers in its base language, and only a code nobody ships (or no code) is English.
"""

from __future__ import annotations

import pytest

from app.modules.ai.router import advisor_language_name


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("pt", "Portuguese"),
        ("pt-BR", "Brazilian Portuguese"),
        ("pt_br", "Brazilian Portuguese"),
        ("PT-br", "Brazilian Portuguese"),
        ("es", "Spanish"),
        ("es-MX", "Mexican Spanish"),
        ("es-CL", "Chilean Spanish"),
        ("es-CO", "Colombian Spanish"),
        ("es-AR", "Spanish"),  # a region the product does not name: base language
        ("en-US", "American English"),
        ("en-GB", "British English"),
        ("zh", "Chinese"),
        ("zh-HK", "Traditional Chinese"),
        ("zh-TW", "Traditional Chinese"),  # resolves to the Hong Kong bundle, as everywhere else
        ("de-AT", "German"),
        ("ru", "Russian"),
        ("en", "English"),
    ],
)
def test_the_language_follows_the_code_the_ui_sends(locale: str, expected: str) -> None:
    assert advisor_language_name(locale).startswith(expected)


@pytest.mark.parametrize("locale", [None, "", "   ", "xx", "xx-YY", 42, "tlh"])
def test_a_missing_or_unknown_code_is_english(locale: object) -> None:
    assert advisor_language_name(locale) == "English"  # type: ignore[arg-type]


def test_brazilian_portuguese_asks_for_brazilian_terminology() -> None:
    name = advisor_language_name("pt-BR")
    assert "Brazilian" in name and "terminology" in name


def test_every_language_the_ui_offers_has_a_name_that_is_not_english() -> None:
    """The base codes the old table carried keep resolving (no language was lost)."""
    for code in ("de", "fr", "es", "pt", "ru", "zh", "ar", "hi", "tr", "it", "nl", "pl", "ja", "ko", "uk", "el", "he"):
        assert advisor_language_name(code) != "English", code
