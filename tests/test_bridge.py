"""The voice bridge, driven by fake speech services, a fake model turn and a fake call: no network. Covers the greeting, a turn, a tool, barge-in and the call-length watchdog."""
import asyncio

import pytest

from fake_payer import bridge as bridge_module
from fake_payer.anthropic_streaming_client import StreamedAssistantMessage, ToolUseCall
from fake_payer.bridge import BridgeSettings, VoiceBridge
from fake_payer.soniox_streaming_client import (
    STTFinalTranscript, STTPartialTranscript, STTSpeechEnded, STTSpeechStarted, TTSAudioChunk, TTSSynthesisComplete,
)

END = object()


class FakeSTT:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.audio = []
        self.queue = asyncio.Queue()

    async def connect(self): pass
    async def send_audio(self, data): self.audio.append(data)
    async def finalize(self): pass
    async def close(self): self.queue.put_nowait(END)

    async def events(self):
        while True:
            event = await self.queue.get()
            if event is END:
                return
            yield event


class FakeTTS:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.queue = asyncio.Queue()
        self.synthesized, self.chunks, self.finalized, self.cancelled, self.streams = [], [], [], 0, 0

    async def connect(self): pass
    async def close(self): self.queue.put_nowait(END)
    async def synthesize(self, text, language=None):
        self.synthesized.append(text)
        return f"greeting-{len(self.synthesized)}"

    async def begin_stream(self, language=None):
        self.streams += 1
        return f"stream-{self.streams}"

    async def send_text_chunk(self, text, synthesis_id): self.chunks.append((synthesis_id, text))
    async def finalize_stream(self, synthesis_id): self.finalized.append(synthesis_id)
    async def cancel(self): self.cancelled += 1

    async def events(self):
        while True:
            event = await self.queue.get()
            if event is END:
                return
            yield event


class FakeCall:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.played, self.closed = [], asyncio.Event()

    async def receive_audio(self):
        data = await self.incoming.get()
        return None if data is END else data

    async def send_audio(self, data): self.played.append(data)
    async def close(self):
        self.closed.set()
        self.incoming.put_nowait(END)


@pytest.fixture
def env(monkeypatch):
    made = {}

    def stt_factory(**kw): made["stt"] = FakeSTT(**kw); return made["stt"]
    def tts_factory(**kw): made["tts"] = FakeTTS(**kw); return made["tts"]
    monkeypatch.setattr(bridge_module, "SonioxSTTClient", stt_factory)
    monkeypatch.setattr(bridge_module, "SonioxTTSClient", tts_factory)
    made["call"] = FakeCall()
    made["turns"] = []                  # what the fake model was asked: a snapshot of the messages each time
    return made


def settings(**kw):
    return BridgeSettings(call_uuid="call-1", greeting="This is a fictional line.", soniox_api_key="key", **kw)


def install_model(monkeypatch, env, script):
    """`script(messages, on_text, cancel_event)` is an async function returning a StreamedAssistantMessage or None."""
    async def fake_run_claude_turn(messages, tools, system_prompt, on_text, on_tool_use, cancel_event, **_):
        env["turns"].append([dict(m) for m in messages])
        return await script(messages, on_text, cancel_event)
    monkeypatch.setattr(bridge_module, "run_claude_turn", fake_run_claude_turn)


async def until(predicate, seconds=2.0):
    for _ in range(int(seconds / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def text_message(text):
    return StreamedAssistantMessage(content=[{"type": "text", "text": text}], stop_reason="end_turn")


async def say(env, text):
    """The caller says something: Soniox sees speech start, a final transcript, then the speech end."""
    for event in (STTSpeechStarted(), STTFinalTranscript(text=text), STTSpeechEnded()):
        await env["stt"].queue.put(event)


async def test_the_greeting_is_spoken_first_in_the_configured_voice_and_the_model_knows_it(env, monkeypatch):
    bridge = VoiceBridge(settings(tts_voice="Adrian"), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "tts" in env and env["tts"].synthesized)
    assert env["tts"].synthesized == ["This is a fictional line."]
    assert env["tts"].kwargs["voice"] == "Adrian" and env["tts"].kwargs["sample_rate"] == 8000
    assert env["stt"].kwargs["sample_rate"] == 8000
    env["call"].incoming.put_nowait(END)
    await task
    assert bridge.terminated_by == "caller"
    assert bridge.transcript[0].role == "assistant" and bridge.transcript[0].text == "This is a fictional line."
    assert bridge._messages[1] == {"role": "assistant", "content": "This is a fictional line."}


async def test_caller_audio_goes_to_speech_to_text_untouched(env, monkeypatch):
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env)
    env["call"].incoming.put_nowait(b"\x01\x02" * 80)
    await until(lambda: env["stt"].audio)
    assert env["stt"].audio == [b"\x01\x02" * 80]
    env["call"].incoming.put_nowait(END)
    await task


async def test_a_turn_streams_the_models_words_into_speech_and_plays_the_audio(env, monkeypatch):
    async def script(messages, on_text, cancel):
        await on_text("Your deductible ")
        await on_text("is fifty dollars.")
        return text_message("Your deductible is fifty dollars.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "what is my deductible")
    await until(lambda: env["tts"].finalized)
    assert env["tts"].chunks == [("stream-1", "Your deductible "), ("stream-1", "is fifty dollars.")]
    assert env["turns"][0][-1] == {"role": "user", "content": "what is my deductible"}
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"audio-1"))
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="stream-1"))
    await until(lambda: env["call"].played)
    assert env["call"].played == [b"audio-1"]
    env["call"].incoming.put_nowait(END)
    await task
    assert [t.role for t in bridge.transcript] == ["assistant", "user", "assistant"]
    assert bridge.transcript[-1].text == "Your deductible is fifty dollars."


async def test_a_turn_is_taken_when_the_words_stop_even_if_soniox_never_says_the_caller_has_finished(env, monkeypatch):
    monkeypatch.setattr(bridge_module, "ENDPOINT_FALLBACK_SECONDS", 0.2)

    async def script(messages, on_text, cancel):
        await on_text("Yes, covered.")
        return text_message("Yes, covered.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["stt"].queue.put(STTSpeechStarted())
    await env["stt"].queue.put(STTFinalTranscript(text="can you confirm that "))
    await env["stt"].queue.put(STTPartialTranscript(text="this patient is covered"))
    await until(lambda: env["turns"])
    assert env["turns"][0][-1] == {"role": "user", "content": "can you confirm that this patient is covered"}
    env["call"].incoming.put_nowait(END)
    await task


async def test_the_final_versions_of_words_already_answered_are_not_a_second_turn(env, monkeypatch):
    monkeypatch.setattr(bridge_module, "ENDPOINT_FALLBACK_SECONDS", 0.2)

    async def script(messages, on_text, cancel):
        await on_text("Yes.")
        return text_message("Yes.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["stt"].queue.put(STTSpeechStarted())
    await env["stt"].queue.put(STTPartialTranscript(text="is the patient covered"))
    await until(lambda: env["turns"])
    await env["stt"].queue.put(STTFinalTranscript(text="is the patient covered"))      # Soniox finalises them late
    await env["stt"].queue.put(STTSpeechEnded())
    await asyncio.sleep(0.5)
    assert len(env["turns"]) == 1
    env["call"].incoming.put_nowait(END)
    await task


async def test_a_tool_the_model_asks_for_is_run_and_its_result_goes_back_to_the_model(env, monkeypatch):
    calls = []

    async def lookup(arguments):
        calls.append(arguments)
        return {"percent": 80}

    async def script(messages, on_text, cancel):
        if len(env["turns"]) == 1:
            return StreamedAssistantMessage(content=[{"type": "tool_use", "id": "t1", "name": "lookup", "input": {"code": "D0120"}}], stop_reason="tool_use")
        await on_text("Eighty percent.")
        return text_message("Eighty percent.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {"lookup": ({"name": "lookup"}, lookup)}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "what does the exam pay")
    await until(lambda: env["tts"].finalized)
    assert calls == [{"code": "D0120"}]
    result_block = env["turns"][1][-1]["content"][0]
    assert result_block["type"] == "tool_result" and result_block["tool_use_id"] == "t1" and '"percent": 80' in result_block["content"]
    env["call"].incoming.put_nowait(END)
    await task


async def test_an_unknown_or_failing_tool_is_reported_to_the_model_and_the_call_goes_on(env, monkeypatch):
    async def broken(arguments):
        raise RuntimeError("boom with a secret detail")

    async def script(messages, on_text, cancel):
        if len(env["turns"]) == 1:
            return StreamedAssistantMessage(content=[
                {"type": "tool_use", "id": "a", "name": "missing", "input": {}},
                {"type": "tool_use", "id": "b", "name": "broken", "input": {}}], stop_reason="tool_use")
        await on_text("I could not look that up.")
        return text_message("I could not look that up.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {"broken": ({"name": "broken"}, broken)}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "anything")
    await until(lambda: env["tts"].finalized)
    blocks = env["turns"][1][-1]["content"]
    assert all(b["is_error"] for b in blocks) and "secret detail" not in str(blocks)
    assert bridge.terminated_by is None
    env["call"].incoming.put_nowait(END)
    await task


async def test_barge_in_stops_speech_and_the_model_and_drops_audio_already_buffered(env, monkeypatch):
    seen_cancel = {}

    async def script(messages, on_text, cancel):
        seen_cancel["event"] = cancel
        await on_text("Let me read you the whole plan. ")
        await cancel.wait()                    # still talking when the caller breaks in
        return text_message("never finished")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="greeting-1"))      # the greeting has finished playing
    await asyncio.sleep(0.05)
    assert env["tts"].cancelled == 0
    await say(env, "tell me about the plan")
    await until(lambda: env["tts"].chunks)
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"before"))
    await until(lambda: env["call"].played)
    await env["stt"].queue.put(STTSpeechStarted())               # the caller talks over the line
    await until(lambda: env["tts"].cancelled)
    assert seen_cancel["event"].is_set()
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"stale"))
    await asyncio.sleep(0.05)
    assert env["call"].played == [b"before"]                     # the buffered audio of the cancelled reply never plays
    assert not env["tts"].finalized                              # and a cancelled stream is not also finalized
    assert [t.role for t in bridge.transcript] == ["assistant", "user"]      # a cancelled reply is not kept
    env["call"].incoming.put_nowait(END)
    await task


async def test_the_watchdog_hangs_up_at_the_maximum_call_length(env, monkeypatch):
    bridge = VoiceBridge(settings(max_call_seconds=0.2), {}, "persona")
    await asyncio.wait_for(bridge.run(env["call"]), timeout=3)
    assert env["call"].closed.is_set() and bridge.terminated_by == "watchdog"


async def test_a_missing_soniox_key_stops_the_call_before_it_starts(env):
    bridge = VoiceBridge(BridgeSettings(call_uuid="c", greeting="hi", soniox_api_key=""), {}, "persona")
    with pytest.raises(RuntimeError):
        await bridge.run(env["call"])
    assert bridge.terminated_by == "error"


async def test_the_caller_talking_over_the_greeting_cuts_it_off(env, monkeypatch):
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["stt"].queue.put(STTSpeechStarted())
    await until(lambda: env["tts"].cancelled == 1)
    env["call"].incoming.put_nowait(END)
    await task


async def test_at_the_length_limit_the_time_is_up_message_is_played_before_the_hang_up(env, monkeypatch):
    from fake_payer import audio
    monkeypatch.setattr(audio, "FRAME_SECONDS", 0)
    bridge = VoiceBridge(settings(max_call_seconds=0.2, time_up_audio=b"t" * 640), {}, "persona")
    await asyncio.wait_for(bridge.run(env["call"]), timeout=3)
    assert env["call"].played == [b"t" * 320, b"t" * 320] and env["call"].closed.is_set() and bridge.terminated_by == "watchdog"


async def test_audio_is_sent_at_the_pace_it_is_heard_not_all_at_once(env, monkeypatch):
    """Soniox synthesizes a reply far faster than real time. Sent all at once it would sit in the telephony provider's buffer, and a barge-in could not reach it."""
    async def script(messages, on_text, cancel):
        await on_text("A long answer.")
        return text_message("A long answer.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="greeting-1"))
    await asyncio.sleep(0.05)
    await say(env, "go on")
    await until(lambda: env["tts"].chunks)
    half_second = 8000                                              # PCM16 at 8 kHz is 16000 bytes a second
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"\x01" * half_second))
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="stream-1"))
    await asyncio.sleep(0.1)
    sent_early = sum(len(f) for f in env["call"].played)
    assert 0 < sent_early < half_second * 0.75                       # a head start of a fraction of a second, not the whole reply
    await until(lambda: sum(len(f) for f in env["call"].played) == half_second, seconds=2.0)
    assert all(len(f) <= 320 for f in env["call"].played)           # in 20 ms frames
    env["call"].incoming.put_nowait(END)
    await task


async def test_a_caller_breaking_in_while_the_reply_is_still_playing_cuts_it_off_even_though_it_finished_generating(env, monkeypatch):
    """The real bug: the whole reply was synthesized in a moment, so the bridge thought the agent had finished speaking while the caller was still hearing it, and a barge-in
    never fired."""
    async def script(messages, on_text, cancel):
        await on_text("A very long answer indeed.")
        return text_message("A very long answer indeed.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="greeting-1"))
    await asyncio.sleep(0.05)
    await say(env, "tell me everything")
    await until(lambda: env["tts"].chunks)
    two_seconds = 32000
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"\x01" * two_seconds))
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="stream-1"))      # generation is finished; two seconds of speech are still to be heard
    await asyncio.sleep(0.4)
    assert env["tts"].cancelled == 0
    await env["stt"].queue.put(STTSpeechStarted())                                 # the caller talks over it
    await until(lambda: env["tts"].cancelled == 1)
    sent_at_cutoff = sum(len(f) for f in env["call"].played)
    await asyncio.sleep(0.5)
    assert sum(len(f) for f in env["call"].played) == sent_at_cutoff               # nothing more is sent after the cut-off
    assert sent_at_cutoff < two_seconds * 0.5                                      # and most of the reply was never sent at all
    env["call"].incoming.put_nowait(END)
    await task


async def test_a_lookup_turn_plays_the_stored_one_moment_at_once_and_the_answer_follows_it(env, monkeypatch):
    """The lookup and the second model call take a second or more; the caller hears "one moment" straight away and the answer queues behind it."""
    from fake_payer import audio
    monkeypatch.setattr(audio, "FRAME_SECONDS", 0)
    calls = []

    async def lookup(arguments):
        calls.append(arguments)
        return {"percent": 80}

    async def script(messages, on_text, cancel):
        if len(env["turns"]) == 1:
            return StreamedAssistantMessage(content=[{"type": "tool_use", "id": "t1", "name": "lookup", "input": {"x": 1}}], stop_reason="tool_use")
        await on_text("Eighty percent.")
        return text_message("Eighty percent.")

    async def fake_run_claude_turn(messages, tools, system_prompt, on_text, on_tool_use, cancel_event, **_):
        env["turns"].append([dict(m) for m in messages])
        result = await script(messages, on_text, cancel_event)
        for tu in result.tool_uses:
            await on_tool_use(tu)                              # the real client reports a tool use as it is assembled, before the turn returns
        return result
    monkeypatch.setattr(bridge_module, "run_claude_turn", fake_run_claude_turn)
    bridge = VoiceBridge(settings(hold_audio=b"H" * 640, hold_text="One moment."), {"lookup": ({"name": "lookup"}, lookup)}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="greeting-1"))
    await asyncio.sleep(0.05)
    await say(env, "what does it pay")
    await until(lambda: env["tts"].finalized)                                 # the answer was generated
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"A" * 640))
    await until(lambda: sum(len(f) for f in env["call"].played) == 1280, seconds=3)
    played = b"".join(env["call"].played)
    assert played == b"H" * 640 + b"A" * 640                                  # the stored phrase first, then the answer, nothing dropped
    assert [t.role for t in bridge.transcript] == ["assistant", "user", "assistant", "assistant", "tool_result", "assistant"]
    assert bridge.transcript[2].text == "One moment."
    assert calls == [{"x": 1}]
    env["call"].incoming.put_nowait(END)
    await task


async def test_no_one_moment_when_the_model_has_already_started_speaking(env, monkeypatch):
    async def lookup(arguments):
        return {}

    async def fake_run_claude_turn(messages, tools, system_prompt, on_text, on_tool_use, cancel_event, **_):
        env["turns"].append(1)
        if len(env["turns"]) == 1:
            await on_text("Let me check. ")                    # it speaks first, then asks for the lookup
            tu = ToolUseCall(id="t1", name="lookup", input={})
            await on_tool_use(tu)
            return StreamedAssistantMessage(content=[{"type": "text", "text": "Let me check. "}, {"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}], stop_reason="tool_use")
        await on_text("Done.")
        return text_message("Done.")
    monkeypatch.setattr(bridge_module, "run_claude_turn", fake_run_claude_turn)
    bridge = VoiceBridge(settings(hold_audio=b"H" * 640, hold_text="One moment."), {"lookup": ({"name": "lookup"}, lookup)}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="greeting-1"))
    await asyncio.sleep(0.05)
    await say(env, "hello")
    await until(lambda: env["tts"].finalized)
    assert "One moment." not in [t.text for t in bridge.transcript]
    env["call"].incoming.put_nowait(END)
    await task


async def test_how_long_each_reply_took_to_begin_is_measured(env, monkeypatch):
    async def script(messages, on_text, cancel):
        await asyncio.sleep(0.15)                              # the model takes a moment
        await on_text("Hello.")
        return text_message("Hello.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="greeting-1"))
    await asyncio.sleep(0.05)
    await say(env, "hi")
    await until(lambda: env["tts"].chunks)
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"x" * 320))
    await until(lambda: bridge.reply_latencies_ms)
    assert 140 <= bridge.reply_latencies_ms[0] < 1000
    assert len(bridge.reply_latencies_ms) == 1                 # the greeting is not a reply, and later audio of the same reply is not counted again
    env["call"].incoming.put_nowait(END)
    await task


async def test_the_representative_ends_the_call_after_the_goodbye_has_been_heard(env, monkeypatch):
    monkeypatch.setattr(bridge_module, "HANG_UP_AFTER_SPEECH_SECONDS", 0.05)
    monkeypatch.setattr(bridge_module, "HANG_UP_TONE_SECONDS", 0.3)

    async def script(messages, on_text, cancel):
        if len(env["turns"]) == 1:
            await on_text("Goodbye.")
            return StreamedAssistantMessage(content=[{"type": "text", "text": "Goodbye."}, {"type": "tool_use", "id": "e1", "name": "end_call", "input": {}}], stop_reason="tool_use")
        return text_message("")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    assert any(t["name"] == "end_call" for t in bridge._tool_defs_anthropic)
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "that is all, thank you, goodbye")
    await until(lambda: env["tts"].finalized)
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"\x00" * 640))
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="stream-1"))
    await asyncio.wait_for(env["call"].closed.wait(), timeout=3)
    await task
    assert bridge.terminated_by == "hangup" and env["call"].played
    assert any(len(frame) == 320 for frame in env["call"].played)                       # and then the caller heard the dial tone until the line closed                     # the goodbye was played before the line closed


async def test_the_representative_does_not_hang_up_when_the_caller_only_says_thanks(env, monkeypatch):
    results = []

    async def script(messages, on_text, cancel):
        last = messages[-1]
        if isinstance(last.get("content"), list):                               # the tool result of the refused end_call
            results.append(last["content"][0])
            await on_text("Of course, I am here.")
            return text_message("Of course, I am here.")
        await on_text("You are welcome. Goodbye.")
        return StreamedAssistantMessage(content=[{"type": "text", "text": "You are welcome. Goodbye."}, {"type": "tool_use", "id": "e1", "name": "end_call", "input": {}}], stop_reason="tool_use")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "that is all, thank you")
    await until(lambda: results)
    assert results[0].get("is_error") and "not said goodbye" in results[0]["content"]
    assert bridge.terminated_by is None and not env["call"].closed.is_set()
    spoken = "".join(text for _id, text in env["tts"].chunks)
    assert "welcome" in spoken.lower() and "goodbye" not in spoken.lower()                 # the word was never spoken, not only the hang-up refused
    env["call"].incoming.put_nowait(END)
    await task


async def test_a_goodbye_the_caller_said_first_is_answered_with_one_and_the_line_closes(env, monkeypatch):
    monkeypatch.setattr(bridge_module, "HANG_UP_AFTER_SPEECH_SECONDS", 0.05)
    monkeypatch.setattr(bridge_module, "HANG_UP_TONE_SECONDS", 0.2)

    async def script(messages, on_text, cancel):
        if len(env["turns"]) == 1:
            await on_text("You're welcome. ")
            await on_text("Goodbye.")
            return StreamedAssistantMessage(content=[{"type": "text", "text": "You're welcome. Goodbye."}, {"type": "tool_use", "id": "e1", "name": "end_call", "input": {}}], stop_reason="tool_use")
        return text_message("")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "thank you, Dana, goodbye")
    await until(lambda: env["tts"].finalized)
    spoken = "".join(text for _id, text in env["tts"].chunks)
    assert "Goodbye" in spoken                                                          # the caller said it first, so it is said back
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="stream-1", pcm16_bytes=b"\x00" * 640))
    await env["tts"].queue.put(TTSSynthesisComplete(synthesis_id="stream-1"))
    await asyncio.wait_for(env["call"].closed.wait(), timeout=3)
    await task
    assert bridge.terminated_by == "hangup"


async def test_the_call_is_not_ended_while_the_caller_is_still_asking(env, monkeypatch):
    async def script(messages, on_text, cancel):
        await on_text("Yes.")
        return text_message("Yes.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await say(env, "is it covered")
    await until(lambda: env["tts"].finalized)
    await asyncio.sleep(0.3)
    assert not env["call"].closed.is_set()
    env["call"].incoming.put_nowait(END)
    await task


async def test_with_no_time_limit_the_call_goes_on_until_someone_hangs_up(env, monkeypatch):
    bridge = VoiceBridge(settings(max_call_seconds=0), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await asyncio.sleep(0.3)
    assert not env["call"].closed.is_set() and not task.done()
    env["call"].incoming.put_nowait(END)
    await asyncio.wait_for(task, timeout=3)
    assert bridge.terminated_by == "caller"


async def test_hearing_a_dial_tone_the_line_hangs_up(env, monkeypatch):
    from fake_payer.tone import dial_tone_pcm
    bridge = VoiceBridge(settings(), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    tone = dial_tone_pcm(1.0)
    for start in range(0, len(tone), 320):
        env["call"].incoming.put_nowait(tone[start:start + 320])
    await asyncio.wait_for(env["call"].closed.wait(), timeout=3)
    await asyncio.wait_for(task, timeout=3)
    assert bridge.terminated_by == "caller"


async def test_while_audibly_speaking_the_line_carries_on_when_talked_over_and_the_words_are_not_a_turn(env, monkeypatch):
    async def script(messages, on_text, cancel):
        await on_text("Should not be asked.")
        return text_message("Should not be asked.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(keep_the_floor=True), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="greeting-1", pcm16_bytes=b"\x01" * 16000))      # a second of the greeting, now playing
    await until(lambda: env["call"].played)
    await say(env, "excuse me, one question")                                                              # the caller talks over it
    await asyncio.sleep(0.2)
    assert env["tts"].cancelled == 0 and env["turns"] == []                                                 # not cut off, and what was said is not a turn
    assert bridge._talked_over is False                                                                     # and the next thing the caller says is heard as usual
    env["call"].incoming.put_nowait(END)
    await task


async def test_before_it_is_audible_the_caller_still_has_the_floor(env, monkeypatch):
    bridge = VoiceBridge(settings(keep_the_floor=True), {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["stt"].queue.put(STTSpeechStarted())                                                         # nothing has been heard yet: the pause before a reply is the caller's
    await until(lambda: env["tts"].cancelled == 1)
    env["call"].incoming.put_nowait(END)
    await task


async def test_what_is_decided_about_the_callers_speech_is_logged_without_the_words(env, monkeypatch, caplog):
    import logging

    async def script(messages, on_text, cancel):
        await on_text("Yes.")
        return text_message("Yes.")
    install_model(monkeypatch, env, script)
    bridge = VoiceBridge(settings(keep_the_floor=True), {}, "persona")
    caplog.set_level(logging.INFO, logger="fake_payer.bridge")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: "stt" in env and env["tts"].synthesized)
    await env["tts"].queue.put(TTSAudioChunk(synthesis_id="greeting-1", pcm16_bytes=b"\x01" * 16000))
    await until(lambda: env["call"].played)
    await say(env, "a secret remark made while the greeting plays")
    await asyncio.sleep(0.2)
    env["call"].incoming.put_nowait(END)
    await task
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "caller speech started" in text and "holding_the_floor=True" in text
    assert "caller speech discarded: they talked over the representative" in text and "chars=" in text
    assert "secret remark" not in text                                      # only that it happened and how long, never the words


async def test_a_call_in_another_language_is_opened_by_the_model_with_no_fixed_greeting(env, monkeypatch):
    # The caller chose Spanish at the language menu: nothing fixed is spoken; the model opens the call in Spanish.
    async def script(messages, on_text, cancel_event):
        return text_message("Hola, le atiende el servicio de proveedores. ¿En qué puedo ayudarle?")
    install_model(monkeypatch, env, script)
    spanish = settings(language="es", language_locked=True)
    spanish.greeting = ""                                            # no fixed greeting
    bridge = VoiceBridge(spanish, {}, "persona")
    task = asyncio.create_task(bridge.run(env["call"]))
    await until(lambda: env["turns"])
    assert env["tts"].synthesized == []                              # no fixed greeting in any language
    assert "Spanish" in env["turns"][0][-1]["content"]              # the opening instruction names the language
    assert env["turns"][0][-1]["role"] == "user"
    await until(lambda: bridge.transcript and bridge.transcript[-1].role == "assistant")
    assert bridge.transcript[0].role == "assistant" and "ayudarle" in bridge.transcript[0].text
    assert all(record.text != env["turns"][0][-1]["content"] for record in bridge.transcript)   # the instruction is not the caller's words
    env["call"].incoming.put_nowait(END)
    await task
