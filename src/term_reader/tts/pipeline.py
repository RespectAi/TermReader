"""Pipelined 2-sentence lookahead TTS synthesizer and Qt6 audio playback controller."""

from __future__ import annotations

import asyncio
import bisect
import logging
import shutil
import tempfile
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Callable, Literal

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

from term_reader.text.cleaner import SpokenSentence
from term_reader.tts.edge_engine import synthesize_edge_clip, warmup_edge_tts
from term_reader.tts.models import SynthesizedClip, WordTiming
from term_reader.tts.sapi_engine import synthesize_sapi_clip

logger = logging.getLogger(__name__)


class TTSPipeline(QObject):
    """Synthesizes sentences with 2-sentence lookahead and drives 60 Hz synchronized playback.

    Signals:
        state_changed(state): "idle" | "loading" | "playing" | "paused" | "finished"
        sentence_started(sentence_idx, engine): emitted when a new sentence starts playing
        word_tick(sentence_idx, word_timing): emitted at ~60 Hz while playing
        engine_changed(engine): "edge" | "sapi"
        error_occurred(message): non-fatal status warning
    """

    state_changed = Signal(str)
    sentence_started = Signal(int, str)
    word_tick = Signal(int, object)
    engine_changed = Signal(str)
    error_occurred = Signal(str)

    _clip_ready = Signal(int, int, object)   # (generation, sentence_idx, SynthesizedClip)
    _clip_failed = Signal(int, int, str)     # (generation, sentence_idx, error_msg)
    _offline_entered = Signal(float)         # delay_sec until next probe (<= 0 stops timer)
    _edge_recovered = Signal(int)            # offline_epoch that recovered online

    LOOKAHEAD = 4
    AUDIO_SYNC_LEAD_MS = 45
    INITIAL_OFFLINE_BACKOFF_SEC = 10.0
    MAX_OFFLINE_BACKOFF_SEC = 30.0

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._temp_dir = Path(tempfile.mkdtemp(prefix="term_reader_audio_"))
        self._sentences: list[SpokenSentence] = []
        self._voice: str = "en-GB-RyanNeural"
        self._speed: float = 1.15
        self._volume: float = 0.95
        self._force_offline: bool = False
        self._active_engine: Literal["edge", "sapi"] = "edge"

        self._generation: int = 0
        self._current_idx: int = 0
        self._state: str = "idle"
        self._clips: dict[int, SynthesizedClip] = {}
        self._in_flight: set[int] = set()
        self._current_clip: SynthesizedClip | None = None
        self._last_word_key: tuple[int, int] | None = None
        self._offline_lock = threading.Lock()
        self._offline_epoch: int = 0
        self._edge_offline_until: float = 0.0
        self._edge_backoff_sec: float = self.INITIAL_OFFLINE_BACKOFF_SEC
        self._edge_probe_running: bool = False
        self._probe_task: asyncio.Task | None = None
        self._pending_mic_hold: bool = False
        self._can_play_check: Callable[[], bool] | None = None

        # Dedicated asyncio thread for non-blocking Edge/SAPI synthesis
        self._loop = asyncio.new_event_loop()
        self._edge_sem: asyncio.Semaphore | None = None
        self._active_tasks: set[asyncio.Task] = set()
        self._loop_thread = threading.Thread(
            target=self._run_loop, name="TermReader-TTS-Synth", daemon=True
        )
        self._loop_thread.start()

        # Qt6 multimedia playback (kept as strong attributes to prevent GC)
        self._audio_output = QAudioOutput(self)
        self._audio_output.setVolume(self._volume)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio_output)
        self._player.mediaStatusChanged.connect(self._on_media_status)
        self._player.errorOccurred.connect(self._on_media_error)

        # High-frequency sync clock (60 Hz)
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(16)
        self._tick_timer.timeout.connect(self._on_tick)

        # Single-shot timer to auto-probe Edge TTS recovery even on short sessions or while idle
        self._offline_probe_timer = QTimer(self)
        self._offline_probe_timer.setSingleShot(True)
        self._offline_probe_timer.timeout.connect(self._on_offline_probe_timer)

        self._clip_ready.connect(self._handle_clip_ready)
        self._clip_failed.connect(self._handle_clip_failed)
        self._offline_entered.connect(self._schedule_offline_probe_timer)
        self._edge_recovered.connect(self._handle_edge_recovered)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        # Keep 1 steady WebSocket stream at a time so parallel TLS handshakes never fight/timeout
        self._edge_sem = asyncio.Semaphore(1)
        self._loop.run_forever()

    def trigger_startup_warmup(self) -> None:
        """Kick off silent background Edge DRM/DNS calibration right after voice is configured."""
        voice = self._voice

        def _start() -> None:
            self._loop.create_task(warmup_edge_tts(voice=voice, timeout_sec=20.0))

        if self._loop.is_running():
            self._loop.call_soon_threadsafe(_start)

    def retry_online_now(self) -> None:
        """Immediately clear offline mode and switch active playback back to Online Edge Neural."""
        self._force_offline = False
        self._mark_edge_online(bump_epoch=True)
        self._offline_probe_timer.stop()
        if self._state in ("playing", "paused", "loading") and self._sentences:
            cur = self._current_idx
            was_paused = self._state == "paused"
            self._player.stop()
            self._tick_timer.stop()
            self._current_clip = None
            self._last_word_key = None
            self._invalidate_cache_from(cur)
            if not was_paused:
                self._start_or_wait_current()

    @property
    def state(self) -> str:
        return self._state

    @property
    def current_index(self) -> int:
        return self._current_idx

    @property
    def sentence_count(self) -> int:
        return len(self._sentences)

    @property
    def active_engine(self) -> str:
        return self._active_engine

    def configure(self, voice: str, speed: float, volume: float = 0.95) -> None:
        voice_changed = voice != self._voice
        speed_changed = abs(speed - self._speed) > 1e-4
        self._voice = voice
        self._speed = speed
        self._volume = max(0.0, min(1.0, volume))
        self._audio_output.setVolume(self._volume)

        if voice_changed:
            # Explicitly picking a new voice resets offline backoff even while idle/finished
            self._mark_edge_online(bump_epoch=True)
            self._offline_probe_timer.stop()

        if self._state in ("playing", "paused", "loading"):
            if voice_changed:
                # Re-synthesize current and queued sentences with new voice
                cur = self._current_idx
                was_paused = self._state == "paused"
                self._player.stop()
                self._tick_timer.stop()
                self._current_clip = None
                self._last_word_key = None
                self._invalidate_cache_from(cur)
                if not was_paused:
                    self._start_or_wait_current()
            elif speed_changed:
                # Apply instant playbackRate ratio on active clip + re-synthesize future clips natively
                if self._current_clip is not None:
                    ratio = max(0.5, min(2.0, self._speed / max(self._current_clip.native_rate, 0.25)))
                    self._player.setPlaybackRate(ratio)
                self._invalidate_cache_from(self._current_idx + 1)
                self._schedule_lookahead()

    def start_sentences(self, sentences: list[SpokenSentence], start_index: int = 0) -> None:
        self.stop(emit_idle=False)
        if not sentences:
            self._set_state("idle")
            return
        # On a fresh read session, if offline cooldown already expired, give Edge Neural a fresh try!
        with self._offline_lock:
            expired = self._edge_offline_until > 0.0 and time.monotonic() >= self._edge_offline_until
        if expired:
            self._mark_edge_online(bump_epoch=True)
        self._sentences = list(sentences)
        self._current_idx = max(0, min(start_index, len(self._sentences) - 1))
        self._generation += 1
        self._clips.clear()
        self._in_flight.clear()
        self._last_word_key = None
        self._set_state("loading")
        self._schedule_lookahead()
        self._start_or_wait_current()

    def append_sentences(self, new_sentences: list[SpokenSentence]) -> None:
        """Append newly streamed sentences seamlessly while playing or right after finishing."""
        if not new_sentences:
            return
        was_finished = self._state == "finished"
        start_at = len(self._sentences)
        for offset, s in enumerate(new_sentences):
            s.index = start_at + offset
            self._sentences.append(s)
        if was_finished:
            self._current_idx = start_at
            self._set_state("loading")
            self._schedule_lookahead()
            self._start_or_wait_current()
        elif self._state in ("playing", "loading", "paused"):
            self._schedule_lookahead()

    def set_playback_guard(self, check: Callable[[], bool] | None) -> None:
        """Register predicate checked right before starting audio (e.g. block when mic is active)."""
        self._can_play_check = check

    def _cancel_stale_tasks_async(self) -> None:
        """Immediately cancel every in-flight asyncio synthesis task so stale jobs never jam the queue."""

        def _cancel_all() -> None:
            for t in list(self._active_tasks):
                if not t.done():
                    t.cancel()
            self._active_tasks.clear()

        if self._loop.is_running():
            self._loop.call_soon_threadsafe(_cancel_all)

    def pause(self) -> None:
        """Pause active or loading playback safely (e.g., when user starts dictating into mic)."""
        if self._state == "playing":
            self._player.pause()
            self._tick_timer.stop()
            self._set_state("paused")
        elif self._state == "loading":
            self._pending_mic_hold = True
            self._set_state("paused")

    def toggle_pause(self) -> None:
        if self._state == "playing":
            self._player.pause()
            self._tick_timer.stop()
            self._set_state("paused")
        elif self._state == "paused":
            self._pending_mic_hold = False
            if self._current_clip is not None:
                self._player.play()
                self._tick_timer.start()
                self._set_state("playing")
            else:
                self._start_or_wait_current()

    def seek_sentence(self, index: int) -> None:
        if not self._sentences:
            return
        clamped = max(0, min(index, len(self._sentences) - 1))
        self._player.stop()
        self._tick_timer.stop()
        self._current_clip = None
        self._current_idx = clamped
        self._last_word_key = None
        self._pending_mic_hold = False
        # Cancel stale background tasks if target isn't cached yet so seeking is instantaneous
        if clamped not in self._clips:
            self._generation += 1
            self._cancel_stale_tasks_async()
            self._in_flight.clear()
        self._set_state("loading")
        self._schedule_lookahead()
        self._start_or_wait_current()

    def next_sentence(self) -> None:
        if self._current_idx + 1 < len(self._sentences):
            self.seek_sentence(self._current_idx + 1)

    def prev_sentence(self) -> None:
        if self._current_idx > 0:
            self.seek_sentence(self._current_idx - 1)
        elif self._sentences:
            self.seek_sentence(0)

    def stop(self, emit_idle: bool = True) -> None:
        self._generation += 1
        self._cancel_stale_tasks_async()
        self._pending_mic_hold = False
        self._tick_timer.stop()
        self._player.stop()
        self._player.setSource(QUrl())
        self._current_clip = None
        self._clips.clear()
        self._in_flight.clear()
        self._sentences = []
        self._current_idx = 0
        self._last_word_key = None
        self._cleanup_temp_files()
        if emit_idle:
            self._set_state("idle")

    def shutdown(self) -> None:
        self._offline_probe_timer.stop()
        self._cancel_probe_async()
        self.stop(emit_idle=False)
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout=2.0)
        except Exception:
            pass
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    def _set_state(self, state: str) -> None:
        if self._state != state:
            self._state = state
            self.state_changed.emit(state)

    def _invalidate_cache_from(self, from_idx: int) -> None:
        self._generation += 1
        self._cancel_stale_tasks_async()
        for k in [idx for idx in self._clips if idx >= from_idx]:
            self._clips.pop(k, None)
        self._in_flight = {idx for idx in self._in_flight if idx < from_idx}

    def _schedule_lookahead(self) -> None:
        gen = self._generation
        end = min(len(self._sentences), self._current_idx + 1 + self.LOOKAHEAD)
        for idx in range(self._current_idx, end):
            if idx in self._clips or idx in self._in_flight:
                continue
            self._in_flight.add(idx)
            sent = self._sentences[idx]
            voice = self._voice
            speed = self._speed

            def _spawn(g: int = gen, s: SpokenSentence = sent, v: str = voice, sp: float = speed) -> None:
                if g != self._generation:
                    return
                task = self._loop.create_task(self._synth_task(g, s, v, sp))
                self._active_tasks.add(task)
                task.add_done_callback(self._active_tasks.discard)

            if self._loop.is_running():
                self._loop.call_soon_threadsafe(_spawn)

    def _cancel_probe_async(self) -> None:
        """Cancel any in-flight Edge recovery probe task cleanly."""
        with self._offline_lock:
            self._edge_probe_running = False

        def _cancel() -> None:
            task = self._probe_task
            self._probe_task = None
            if task is not None and not task.done():
                task.cancel()

        if self._loop.is_running():
            self._loop.call_soon_threadsafe(_cancel)

    def _mark_edge_offline(self, expected_epoch: int | None = None) -> bool:
        with self._offline_lock:
            if expected_epoch is not None and expected_epoch != self._offline_epoch:
                return False
            delay = self._edge_backoff_sec
            self._edge_offline_until = time.monotonic() + delay
            self._edge_backoff_sec = min(self.MAX_OFFLINE_BACKOFF_SEC, self._edge_backoff_sec * 2.0)
        try:
            self._offline_entered.emit(delay)
        except RuntimeError:
            pass
        return True

    def _mark_edge_online(self, bump_epoch: bool = True) -> None:
        with self._offline_lock:
            self._edge_offline_until = 0.0
            self._edge_backoff_sec = self.INITIAL_OFFLINE_BACKOFF_SEC
            if bump_epoch:
                self._offline_epoch += 1
        if bump_epoch:
            self._cancel_probe_async()
        try:
            self._offline_entered.emit(0.0)
        except RuntimeError:
            pass

    def _schedule_offline_probe_timer(self, delay_sec: float) -> None:
        if delay_sec <= 0.0:
            self._offline_probe_timer.stop()
            return
        self._offline_probe_timer.start(max(100, int(delay_sec * 1000) + 100))

    def _on_offline_probe_timer(self) -> None:
        with self._offline_lock:
            should_probe = (
                not self._force_offline
                and self._edge_offline_until > 0.0
                and time.monotonic() >= self._edge_offline_until
            )
        if should_probe:
            self._maybe_spawn_edge_probe(self._voice, self._speed)

    def _handle_edge_recovered(self, epoch: int) -> None:
        with self._offline_lock:
            if epoch != self._offline_epoch:
                return
            self._edge_offline_until = 0.0
            self._edge_backoff_sec = self.INITIAL_OFFLINE_BACKOFF_SEC
        self._offline_probe_timer.stop()
        if self._state in ("playing", "paused", "loading") and self._sentences:
            # Refresh future lookahead clips so the very next sentence uses Online Edge Neural
            self._invalidate_cache_from(self._current_idx + 1)
            self._schedule_lookahead()
        elif self._active_engine != "edge":
            self._active_engine = "edge"
            self.engine_changed.emit("edge")

    def _maybe_spawn_edge_probe(self, voice: str, speed: float) -> None:
        """Probe Edge TTS recovery in the background WITHOUT blocking offline sentence playback."""
        with self._offline_lock:
            if (
                self._force_offline
                or self._edge_probe_running
                or self._edge_offline_until <= 0.0
                or time.monotonic() < self._edge_offline_until
            ):
                return
            self._edge_probe_running = True
            probe_epoch = self._offline_epoch

        async def _probe() -> None:
            probe_path = self._temp_dir / "_edge_probe.mp3"
            try:
                probe_sent = SpokenSentence(
                    index=-1,
                    spoken_text="ok",
                    display_text="ok",
                    char_map=[],
                )
                await synthesize_edge_clip(
                    probe_sent,
                    probe_path,
                    voice=voice,
                    speed=speed,
                    timeout_sec=16.0,
                    max_attempts=2,
                )
                with self._offline_lock:
                    still_valid = probe_epoch == self._offline_epoch
                    if still_valid:
                        self._edge_offline_until = 0.0
                        self._edge_backoff_sec = self.INITIAL_OFFLINE_BACKOFF_SEC
                if still_valid:
                    logger.info("Edge TTS recovered — switching back to online Neural voice.")
                    try:
                        self._edge_recovered.emit(probe_epoch)
                    except RuntimeError:
                        pass
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    "Edge TTS recovery probe failed (%s: %s) — staying offline",
                    type(exc).__name__,
                    exc,
                )
                self._mark_edge_offline(expected_epoch=probe_epoch)
            finally:
                try:
                    probe_path.unlink(missing_ok=True)
                except OSError:
                    pass
                cur_task = asyncio.current_task()
                if self._probe_task is cur_task:
                    self._probe_task = None
                with self._offline_lock:
                    self._edge_probe_running = False

        def _start_probe() -> None:
            self._probe_task = self._loop.create_task(_probe())

        if self._loop.is_running():
            self._loop.call_soon_threadsafe(_start_probe)
        else:
            with self._offline_lock:
                self._edge_probe_running = False

    async def _synth_task(
        self, gen: int, sentence: SpokenSentence, voice: str, speed: float
    ) -> None:
        if gen != self._generation:
            return
        # When already known offline, go STRAIGHT to fast local OneCore (~160 ms) and check
        # online recovery in a separate non-blocking background probe — zero 5s stall between sentences!
        with self._offline_lock:
            in_offline_mode = self._edge_offline_until > 0.0
            epoch = self._offline_epoch
        use_edge = not self._force_offline and not in_offline_mode
        if in_offline_mode:
            self._maybe_spawn_edge_probe(voice, speed)

        clip: SynthesizedClip | None = None
        if use_edge:
            mp3_path = self._temp_dir / f"g{gen}_s{sentence.index}.mp3"
            try:
                if self._edge_sem is not None:
                    async with self._edge_sem:
                        if gen != self._generation:
                            return
                        # Re-check AFTER acquiring semaphore: if an earlier sentence just failed
                        # and switched to offline mode, skip Edge immediately (0 ms wait!).
                        with self._offline_lock:
                            now_offline = self._edge_offline_until > 0.0
                            epoch = self._offline_epoch
                        if now_offline:
                            use_edge = False
                        else:
                            clip = await synthesize_edge_clip(
                                sentence, mp3_path, voice=voice, speed=speed
                            )
                            with self._offline_lock:
                                was_offline = self._edge_offline_until > 0.0
                            if was_offline:
                                self._mark_edge_online(bump_epoch=False)
                else:
                    clip = await synthesize_edge_clip(
                        sentence, mp3_path, voice=voice, speed=speed
                    )
                    with self._offline_lock:
                        was_offline = self._edge_offline_until > 0.0
                    if was_offline:
                        self._mark_edge_online(bump_epoch=False)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if gen != self._generation:
                    return
                logger.warning(
                    "Edge TTS failed (%s: %s) — switching immediately to fast Windows OneCore offline",
                    type(exc).__name__,
                    exc,
                )
                self._mark_edge_offline(expected_epoch=epoch)

        if gen != self._generation:
            return

        if clip is None:
            wav_path = self._temp_dir / f"g{gen}_s{sentence.index}.wav"
            try:
                locale = voice[:5] if len(voice) >= 5 else "en-GB"
                clip = await asyncio.to_thread(
                    synthesize_sapi_clip, sentence, wav_path, locale, speed
                )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if gen == self._generation:
                    self._clip_failed.emit(gen, sentence.index, str(exc))
                return

        if gen == self._generation:
            self._clip_ready.emit(gen, sentence.index, clip)

    def _handle_clip_ready(self, gen: int, sentence_idx: int, clip: SynthesizedClip) -> None:
        if gen != self._generation:
            return
        self._in_flight.discard(sentence_idx)
        self._clips[sentence_idx] = clip
        if clip.engine != self._active_engine:
            self._active_engine = clip.engine
            self.engine_changed.emit(clip.engine)
        if sentence_idx == self._current_idx and self._state == "loading":
            self._play_clip(clip)

    def _handle_clip_failed(self, gen: int, sentence_idx: int, err: str) -> None:
        if gen != self._generation:
            return
        self._in_flight.discard(sentence_idx)
        self.error_occurred.emit(f"TTS error on sentence {sentence_idx + 1}: {err}")
        if sentence_idx == self._current_idx:
            # Skip failing sentence cleanly
            if self._current_idx + 1 < len(self._sentences):
                self._current_idx += 1
                self._schedule_lookahead()
                self._start_or_wait_current()
            else:
                self._set_state("finished")

    def _start_or_wait_current(self) -> None:
        clip = self._clips.get(self._current_idx)
        if clip is not None:
            self._play_clip(clip)
        else:
            self._set_state("loading")
            self._schedule_lookahead()

    def _play_clip(self, clip: SynthesizedClip) -> None:
        # Never start blasting audio if user is currently dictating into their microphone!
        if self._pending_mic_hold or (
            self._can_play_check is not None and not self._can_play_check()
        ):
            self._current_clip = None
            self._set_state("paused")
            return
        self._current_clip = clip
        self._last_word_key = None
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(clip.audio_path))
        ratio = max(0.5, min(2.0, self._speed / max(clip.native_rate, 0.25)))
        self._player.setPlaybackRate(ratio)
        self._player.play()
        self._set_state("playing")
        self.sentence_started.emit(clip.sentence_index, clip.engine)
        self._tick_timer.start()
        self._schedule_lookahead()

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia and self._state == "playing":
            self._tick_timer.stop()
            # Clean up old finished clip two sentences behind to keep disk tiny
            stale = self._clips.pop(self._current_idx - 2, None)
            if stale is not None:
                try:
                    Path(stale.audio_path).unlink(missing_ok=True)
                except OSError:
                    pass

            if self._current_idx + 1 < len(self._sentences):
                self._current_idx += 1
                self._start_or_wait_current()
            else:
                self._current_clip = None
                self._set_state("finished")

    def _on_media_error(self, error: QMediaPlayer.Error, error_string: str) -> None:
        if error != QMediaPlayer.Error.NoError:
            logger.warning("QMediaPlayer error: %s", error_string)
            self.error_occurred.emit(f"Audio playback error: {error_string}")

    def _on_tick(self) -> None:
        if self._state != "playing" or self._current_clip is None:
            return
        pos_ms = int(self._player.position()) + self.AUDIO_SYNC_LEAD_MS
        words = self._current_clip.words
        if not words:
            return

        # Binary search for active word at pos_ms
        starts = [w.start_ms for w in words]
        idx = bisect.bisect_right(starts, pos_ms) - 1
        if idx < 0:
            idx = 0
        w = words[idx]
        key = (self._current_clip.sentence_index, idx)
        if key != self._last_word_key:
            self._last_word_key = key
            self.word_tick.emit(self._current_clip.sentence_index, w)

    def _cleanup_temp_files(self) -> None:
        if not self._temp_dir.exists():
            return
        for p in self._temp_dir.iterdir():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
