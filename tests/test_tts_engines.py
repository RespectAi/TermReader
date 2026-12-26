"""Tests for TTS rate mapping and offline Windows SAPI5 synthesis with word boundaries."""

from __future__ import annotations

from pathlib import Path

from term_reader.text.block_detector import GridLine
from term_reader.text.cleaner import clean_grid_lines
from term_reader.tts.models import speed_to_edge_rate, speed_to_sapi_rate
from term_reader.tts.sapi_engine import synthesize_sapi_clip


def test_speed_conversions() -> None:
    assert speed_to_edge_rate(1.0) == "+0%"
    assert speed_to_edge_rate(1.15) == "+15%"
    assert speed_to_edge_rate(0.75) == "-25%"
    assert speed_to_sapi_rate(1.0) == 0
    assert speed_to_sapi_rate(1.25) > 0
    assert speed_to_sapi_rate(0.75) < 0


def test_sapi_offline_synthesis_produces_wav_and_word_timings(tmp_path: Path) -> None:
    sents = clean_grid_lines([GridLine(row=0, text="TermReader offline fallback works cleanly.")])
    assert len(sents) == 1
    out_wav = tmp_path / "offline_test.wav"
    clip = synthesize_sapi_clip(sents[0], out_wav, preferred_locale="en-GB", speed=1.15)
    assert out_wav.is_file()
    assert out_wav.stat().st_size > 4000
    assert clip.engine == "sapi"
    assert clip.duration_ms > 400
    assert len(clip.words) >= 4
    # Word timestamps must be monotonically non-decreasing
    starts = [w.start_ms for w in clip.words]
    assert starts == sorted(starts)


def test_sapi_evnt_chunk_gives_real_word_boundaries_for_numbers_and_acronyms(
    tmp_path: Path,
) -> None:
    """Verify OneCore/SAPI5 reads real EVNT word boundaries (not flat linear char guesses)."""
    txt = "Testing 166 milliseconds, UIA, and exact boundaries."
    sents = clean_grid_lines([GridLine(row=0, text=txt)])
    out_wav = tmp_path / "evnt_real.wav"
    clip = synthesize_sapi_clip(sents[0], out_wav, preferred_locale="en-GB", speed=1.15)
    by_word = {w.text: w for w in clip.words}
    assert "166" in by_word
    # "166" is only 3 chars, but spoken as "one hundred and sixty-six" (>700ms real speech!).
    # Linear estimation would give <300ms; real EVNT parsing gives ~1100-1600ms!
    dur_166 = by_word["166"].end_ms - by_word["166"].start_ms
    assert dur_166 >= 650, f"Expected real EVNT duration for '166' (>=650ms), got {dur_166}ms"
    # Ensure duplicate sub-word firings on '166' were cleanly merged into 1 WordTiming
    assert sum(1 for w in clip.words if w.text == "166") == 1


def test_pipeline_offline_mode_uses_fast_sapi_without_retrying_edge_per_sentence(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import time
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from term_reader.tts.pipeline import TTSPipeline

    app = QApplication.instance() or QApplication([])
    pipe = TTSPipeline()
    pipe.configure("en-GB-RyanNeural", 1.15, volume=0.0)

    edge_calls = []

    async def fake_edge_fail(*args, **kwargs):
        edge_calls.append(time.monotonic())
        await asyncio.sleep(0.05)
        raise TimeoutError("Simulated offline network")

    monkeypatch.setattr("term_reader.tts.pipeline.synthesize_edge_clip", fake_edge_fail)

    ready_times: list[tuple[int, str, float]] = []
    t0 = time.monotonic()

    def on_ready(_gen: int, idx: int, clip) -> None:
        ready_times.append((idx, clip.engine, (time.monotonic() - t0) * 1000.0))
        if len(ready_times) >= 4:
            pipe.stop()
            app.quit()

    pipe._clip_ready.connect(on_ready)
    QTimer.singleShot(8000, app.quit)

    sents = clean_grid_lines([
        GridLine(row=0, text="First offline sentence."),
        GridLine(row=1, text="Second offline sentence."),
        GridLine(row=2, text="Third offline sentence."),
        GridLine(row=3, text="Fourth offline sentence."),
    ])
    pipe.start_sentences(sents)
    app.exec()
    pipe.shutdown()

    # Edge must ONLY have been tried ONCE — all queued lookahead sentences skip Edge immediately!
    assert len(edge_calls) == 1, f"Expected 1 Edge attempt, got {len(edge_calls)}"
    assert len(ready_times) == 4
    assert all(eng == "sapi" for _idx, eng, _ms in ready_times)
    # Gap between consecutive offline sentences must be well under 1 second (not ~5s!)
    times = sorted(ms for _idx, _eng, ms in ready_times)
    assert times[-1] - times[0] < 1500.0, f"Offline synthesis too slow: {times}"


def test_pipeline_recovers_to_online_on_retry_now_and_fresh_session(
    tmp_path: Path, monkeypatch
) -> None:
    import time
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from term_reader.tts.models import SynthesizedClip, WordTiming
    from term_reader.tts.pipeline import TTSPipeline

    app = QApplication.instance() or QApplication([])
    pipe = TTSPipeline()
    pipe.configure("en-US-AndrewMultilingualNeural", 1.15, volume=0.0)

    # Simulate already being offline with expired cooldown
    pipe._edge_offline_until = time.monotonic() - 1.0

    # Create a tiny valid dummy wav to return as a fake "edge" clip
    sents = clean_grid_lines([GridLine(row=0, text="Back online smoothly.")])
    dummy_wav = tmp_path / "dummy_online.wav"
    base_clip = synthesize_sapi_clip(sents[0], dummy_wav, "en-GB", 1.15)

    async def fake_edge_ok(sentence, output_path, **kwargs):
        return SynthesizedClip(
            sentence_index=sentence.index,
            audio_path=base_clip.audio_path,
            duration_ms=base_clip.duration_ms,
            words=[WordTiming("Back", 0, 200, 0, 4)],
            engine="edge",
            native_rate=1.15,
        )

    monkeypatch.setattr("term_reader.tts.pipeline.synthesize_edge_clip", fake_edge_ok)

    got: list[str] = []

    def on_ready(_gen: int, _idx: int, clip) -> None:
        got.append(clip.engine)
        pipe.stop()
        app.quit()

    pipe._clip_ready.connect(on_ready)
    QTimer.singleShot(5000, app.quit)

    # Fresh start_sentences after expired cooldown must immediately try online Edge!
    pipe.start_sentences(sents)
    app.exec()
    assert got == ["edge"], f"Expected recovery to edge on fresh session, got {got}"

    # Verify retry_online_now() clears an active (non-expired) offline cooldown immediately
    pipe._edge_offline_until = time.monotonic() + 30.0
    pipe.retry_online_now()
    assert pipe._edge_offline_until == 0.0
    pipe.shutdown()


def test_edge_engine_closes_connector_and_falls_back_on_voice_drop(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import edge_tts
    from term_reader.tts.edge_engine import synthesize_edge_clip

    class ConnectionClosedBeforeAudio(Exception):
        pass

    created_connectors = []
    seen_voices: list[str] = []
    seen_max_retries: list[object] = []

    class FakeCommunicate:
        def __init__(
            self,
            text: str,
            voice: str = "",
            *,
            rate: str = "+0%",
            boundary: str = "SentenceBoundary",
            connector=None,
            connect_timeout: int = 10,
            receive_timeout: int = 60,
            max_retries: int = 2,
        ) -> None:
            self.voice = voice
            seen_voices.append(voice)
            seen_max_retries.append(max_retries)
            if connector is not None:
                created_connectors.append(connector)

        async def stream(self):
            if self.voice == "en-US-AndrewMultilingualNeural":
                raise ConnectionClosedBeforeAudio("close code 1006")
            yield {"type": "audio", "data": b"ID3fake-mp3-audio-bytes"}
            yield {
                "type": "WordBoundary",
                "text": "Hello",
                "offset": 0,
                "duration": 2_500_000,
            }

    monkeypatch.setattr(edge_tts, "Communicate", FakeCommunicate)

    sents = clean_grid_lines([GridLine(row=0, text="Hello online fallback.")])
    out_mp3 = tmp_path / "fallback.mp3"
    clip = asyncio.run(
        synthesize_edge_clip(
            sents[0],
            out_mp3,
            voice="en-US-AndrewMultilingualNeural",
            speed=1.15,
            max_attempts=3,
        )
    )
    assert clip.engine == "edge"
    assert out_mp3.is_file()
    assert seen_max_retries == [0, 0, 0]
    assert seen_voices == [
        "en-US-AndrewMultilingualNeural",
        "en-US-AndrewMultilingualNeural",
        "en-US-BrianMultilingualNeural",
    ]
    assert len(created_connectors) == 3
    assert all(conn.closed for conn in created_connectors)


def test_pipeline_voice_change_while_idle_clears_offline_mode() -> None:
    import time
    from PySide6.QtWidgets import QApplication
    from term_reader.tts.pipeline import TTSPipeline

    _app = QApplication.instance() or QApplication([])
    pipe = TTSPipeline()
    try:
        pipe.configure("en-US-AndrewMultilingualNeural", 1.15, volume=0.0)
        assert pipe.state == "idle"
        pipe._edge_offline_until = time.monotonic() + 30.0
        pipe.configure("en-US-EmmaMultilingualNeural", 1.15, volume=0.0)
        assert pipe._edge_offline_until == 0.0
    finally:
        pipe.shutdown()


def test_pipeline_stale_probe_cannot_clobber_manual_retry_online(monkeypatch) -> None:
    import asyncio
    import threading
    import time
    from PySide6.QtWidgets import QApplication
    from term_reader.tts.pipeline import TTSPipeline

    _app = QApplication.instance() or QApplication([])
    pipe = TTSPipeline()
    probe_started = threading.Event()
    probe_finished = threading.Event()

    async def slow_failing_probe(*args, **kwargs):
        probe_started.set()
        try:
            await asyncio.sleep(0.4)
            raise TimeoutError("Stale probe failed")
        finally:
            probe_finished.set()

    monkeypatch.setattr("term_reader.tts.pipeline.synthesize_edge_clip", slow_failing_probe)

    try:
        pipe.configure("en-US-AndrewMultilingualNeural", 1.15, volume=0.0)
        pipe._edge_offline_until = time.monotonic() - 1.0
        pipe._maybe_spawn_edge_probe(pipe._voice, pipe._speed)
        assert probe_started.wait(timeout=2.0)

        # User manually clicks Offline retry while the old probe is still in flight
        pipe.retry_online_now()
        assert pipe._edge_offline_until == 0.0
        assert probe_finished.wait(timeout=2.0)
        time.sleep(0.05)
        assert pipe._edge_offline_until == 0.0
    finally:
        pipe.shutdown()


def test_pipeline_timer_probe_auto_recovers_and_refreshes_future_lookahead(
    tmp_path: Path, monkeypatch
) -> None:
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from term_reader.tts.models import SynthesizedClip, WordTiming
    from term_reader.tts.pipeline import TTSPipeline

    _app = QApplication.instance() or QApplication([])
    pipe = TTSPipeline()
    pipe.INITIAL_OFFLINE_BACKOFF_SEC = 0.2
    pipe._edge_backoff_sec = 0.2
    pipe.configure("en-US-AndrewMultilingualNeural", 1.15, volume=0.0)

    sents = clean_grid_lines([
        GridLine(row=0, text="First sentence while offline."),
        GridLine(row=1, text="Second sentence should refresh online."),
        GridLine(row=2, text="Third sentence should also refresh online."),
    ])
    dummy_wav = tmp_path / "dummy_recovered.wav"
    base_clip = synthesize_sapi_clip(sents[0], dummy_wav, "en-GB", 1.15)

    online_ok = {"ready": False}

    async def toggle_edge(sentence, output_path, **kwargs):
        if not online_ok["ready"]:
            raise TimeoutError("Temporarily offline")
        return SynthesizedClip(
            sentence_index=sentence.index,
            audio_path=base_clip.audio_path,
            duration_ms=base_clip.duration_ms,
            words=[WordTiming("Recovered", 0, 200, 0, 9)],
            engine="edge",
            native_rate=1.15,
        )

    monkeypatch.setattr("term_reader.tts.pipeline.synthesize_edge_clip", toggle_edge)

    loop = QEventLoop()
    refreshed_online_indices: list[int] = []

    def on_ready(_gen: int, idx: int, clip) -> None:
        if clip.engine == "sapi" and idx == 0:
            # All 3 sentences are buffered quickly in SAPI; flip Edge back online and
            # wait for the single-shot recovery timer to auto-probe & refresh idx >= 1.
            online_ok["ready"] = True
        elif clip.engine == "edge" and idx >= 1:
            refreshed_online_indices.append(idx)
            if len(refreshed_online_indices) >= 2:
                pipe.stop()
                loop.quit()

    pipe._clip_ready.connect(on_ready)
    guard = QTimer()
    guard.setSingleShot(True)
    guard.timeout.connect(loop.quit)
    guard.start(5000)

    try:
        pipe.start_sentences(sents)
        loop.exec()
        assert pipe._edge_offline_until == 0.0
        assert set(refreshed_online_indices) >= {1, 2}
    finally:
        guard.stop()
        pipe.shutdown()


