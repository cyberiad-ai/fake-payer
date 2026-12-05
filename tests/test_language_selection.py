"""The language-selection line mode: a language menu, then the conversational line in the caller's language.

The menu is English (the caller has not chosen yet). Non-English speech is produced by the model and the speech pipeline,
so nothing here checks translated wording; these tests check the choices, the routing and the settings they produce.
"""
from pathlib import Path

import pytest

from fake_payer.config import LINE_MODES
from fake_payer.languages import BY_KEY, LANGUAGES, get, opening_greeting
from fake_payer.persona import build_system_prompt
from fake_payer.server import TRANSFER_GREETING, FakePayerServer
from fake_payer.tree import LANGUAGE_TREE_PATH, PhoneTree
from tests.test_tree import walk

LANGUAGE_TREE = PhoneTree.load(Path(LANGUAGE_TREE_PATH))


def test_six_languages_each_on_its_own_key():
    assert set(LANGUAGES) == {"en", "es", "ar", "it", "zh", "ko"}
    assert sorted(BY_KEY) == ["1", "2", "3", "4", "5", "6"]
    assert {lang.english_name for lang in LANGUAGES.values()} == {"English", "Spanish", "Arabic", "Italian", "Chinese", "Korean"}


def test_an_unknown_code_falls_back_to_english():
    assert get("xx").code == "en"


def test_the_language_menu_offers_every_language_and_keys_route_to_it():
    menu = LANGUAGE_TREE.nodes[LANGUAGE_TREE.start]
    assert menu["type"] == "menu"
    assert set(menu["options"]) == set(BY_KEY)
    for key, lang in BY_KEY.items():
        destination = LANGUAGE_TREE.nodes[menu["options"][key]]
        assert destination["type"] == "transfer" and destination["language"] == lang.code


def test_the_menu_names_each_language_in_english():
    menu_text = " ".join(text for _, text in LANGUAGE_TREE.spoken() if "press" in text)
    for lang in LANGUAGES.values():
        assert f"For {lang.english_name}, press {lang.key}." in menu_text


def test_the_language_mode_is_a_configured_line_mode():
    assert "language" in LINE_MODES


@pytest.mark.asyncio
async def test_pressing_a_language_key_hands_over_with_that_language():
    result, _ = await walk([("press 2", "2")], tree=LANGUAGE_TREE)
    assert result.outcome == "transfer" and result.language == "es"


@pytest.mark.asyncio
async def test_a_key_that_is_not_on_the_menu_is_said_so_and_the_menu_starts_again():
    result, call = await walk([("press 2", "9"), ("press 2", "2")], tree=LANGUAGE_TREE)
    assert result.outcome == "transfer" and result.language == "es"
    assert any("Please press a number from 1 to 6." in said for said in call.said)


def test_the_english_hand_over_keeps_the_fixed_greeting():
    assert opening_greeting("en") == TRANSFER_GREETING
    assert opening_greeting(None) == TRANSFER_GREETING


def test_another_language_has_no_fixed_greeting_so_the_model_opens_the_call():
    assert opening_greeting("es") is None


def test_the_persona_speaks_the_chosen_language_and_the_default_is_unchanged():
    base = build_system_prompt("a" * 32)
    chosen = build_system_prompt("a" * 32, "ar")
    assert chosen.startswith(base)
    assert "Speak only in Arabic" in chosen
    assert "Speak only in" not in base


def _config(tmp_path, **changes):
    from fake_payer.config import Config
    base = dict(soniox_api_key="test", anthropic_api_key="test", number="+16175550100", answer_key="test-key", audio_cache_dir=str(tmp_path))
    return Config(**{**base, **changes})


def test_the_server_gives_a_language_hand_over_its_language_and_no_fixed_greeting(tmp_path):
    server = FakePayerServer(_config(tmp_path, line_mode="language"))
    spanish = server._bridge_settings("c" * 32, transferred=True, language="es")
    assert spanish.language == "es" and spanish.language_locked and spanish.greeting == ""
    english = server._bridge_settings("c" * 32, transferred=True, language="en")
    assert english.language == "en" and english.language_locked and english.greeting == TRANSFER_GREETING
    plain = server._bridge_settings("c" * 32, transferred=False)
    assert plain.language == "en" and not plain.language_locked


def test_choosing_the_language_mode_routes_calls_to_it(tmp_path):
    server = FakePayerServer(_config(tmp_path, line_mode="language"))
    assert server._choose_mode() == "language"
