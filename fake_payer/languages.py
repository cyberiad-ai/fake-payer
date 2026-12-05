"""The languages the line can speak, for the language-selection line mode.

A caller presses a key in the language menu (`language.yaml`); the call then goes to the conversational line in that
language. The menu is in English, since a caller has not chosen a language yet. The conversational line speaks the chosen
language itself: the model writes its replies in that language and the speech pipeline (Soniox STT and TTS) hears and
speaks them. No other wording is written per language here.

For an English hand-over the fixed English greeting is spoken. For any other language the model opens the call.
"""
from dataclasses import dataclass
from typing import Dict, Optional

from .persona import PROVIDER_NAME

TRANSFER_GREETING = f"Thank you for holding. This is {PROVIDER_NAME}, provider services. How can I help you?"


@dataclass(frozen=True)
class Language:
    code: str            # the code the speech pipeline uses (Soniox language codes)
    key: str             # the keypad key that selects it in the language menu
    english_name: str    # how the menu and the persona name it ("Speak only in Arabic")


LANGUAGES: Dict[str, Language] = {
    "en": Language("en", "1", "English"),
    "es": Language("es", "2", "Spanish"),
    "ar": Language("ar", "3", "Arabic"),
    "it": Language("it", "4", "Italian"),
    "zh": Language("zh", "5", "Chinese"),
    "ko": Language("ko", "6", "Korean"),
}

BY_KEY: Dict[str, Language] = {lang.key: lang for lang in LANGUAGES.values()}


def get(code: str) -> Language:
    """The language for a code, or English for anything unknown: a call must never be left without a language."""
    return LANGUAGES.get(code, LANGUAGES["en"])


def opening_greeting(code: Optional[str]) -> Optional[str]:
    """The fixed greeting a hand-over speaks: English only. None means the model opens the call in the language."""
    return TRANSFER_GREETING if code in (None, "en") else None
