"""What the phone tree says, as audio in the configured voice.

A prompt is synthesized once with Soniox and kept (in memory and in the cache directory), so a call plays stored audio: the fixed menu prompts are prepared when the line
starts, and an answer built from a member's coverage is kept the first time it is spoken (the same member always gets the same words, so each is synthesized once). A prompt
that cannot be synthesized is played as silence; the call still goes on.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Dict, Iterable

from .config import Config
from .pronunciation import respell
from . import refusals

logger = logging.getLogger(__name__)


class Prompts:
    def __init__(self, config: Config):
        self._config = config
        self._memory: Dict[str, bytes] = {}
        self._loading: Dict[str, "asyncio.Task[bytes]"] = {}

    def _path(self, spoken: str, language: str = "en") -> Path:
        key = f"{self._config.tts_voice}|{self._config.tts_model}|{language}|{spoken}"
        return Path(self._config.audio_cache_dir) / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".pcm")

    async def audio(self, text: str, language: str = "en") -> bytes:
        """The line's audio in a language: from memory, else the cache directory, else synthesized now. Two callers asking for the same line at once share one synthesis."""
        key = f"{language}|{text}"
        if key in self._memory:
            return self._memory[key]
        task = self._loading.get(key)
        if task is None:
            task = self._loading[key] = asyncio.ensure_future(self._load(text, language))
            task.add_done_callback(lambda _t, k=key: self._loading.pop(k, None))
        return await asyncio.shield(task)

    async def _load(self, text: str, language: str = "en") -> bytes:
        # The English voice is given the respelled words ("Ackmee"); the other languages are spoken as written.
        spoken = respell(text) if language == "en" else text    # the cache is keyed on what the voice was given
        path = self._path(spoken, language)
        try:
            if path.is_file():
                pcm = path.read_bytes()
            else:
                pcm = await refusals.synthesize(self._config, spoken, language)
                if not pcm:
                    raise RuntimeError("no audio came back")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(pcm)
        except Exception as exc:
            logger.warning("could not prepare the spoken prompt %r: %s", text[:60], exc)
            return b""                                       # not remembered: the next call tries again
        self._memory[f"{language}|{text}"] = pcm
        return pcm

    async def prepare(self, texts: Iterable, concurrency: int = 3) -> None:
        """Have every line ready, a few at a time. Meant to run in the background while the line already takes calls: a line not ready yet is synthesized when first needed."""
        gate = asyncio.Semaphore(concurrency)

        async def one(item) -> None:
            language, text = ("en", item) if isinstance(item, str) else item
            async with gate:
                await self.audio(text, language)

        await asyncio.gather(*(one(t) for t in dict.fromkeys(texts)))
