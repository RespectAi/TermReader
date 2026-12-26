"""Microsoft Edge Neural TTS engine with native millisecond WordBoundary timestamps."""

from __future__ import annotations

import asyncio
import inspect
import logging
import socket
from pathlib import Path

from term_reader.config import LEGACY_VOICE_ALIASES
from term_reader.text.cleaner import SpokenSentence, align_word_tokens
from term_reader.tts.models import SynthesizedClip, WordTiming, speed_to_edge_rate

logger = logging.getLogger(__name__)

# Tracks whether edge-tts has completed its one-time cold DRM/DNS calibration in this process.
# Cold run 1 can take ~12-15s on higher-latency networks; warm runs complete in ~2-13s.
_edge_warmed_up: bool = False

# Backup online Edge Neural voices used on the final attempt if Microsoft's server drops the
# chosen voice with ConnectionClosedBeforeAudio / NoAudioReceived (close code 1006).
_EDGE_VOICE_FALLBACKS: dict[str, str] = {
    "en-US-AndrewMultilingualNeural": "en-US-BrianMultilingualNeural",
    "en-US-BrianMultilingualNeural": "en-US-AndrewMultilingualNeural",
    "en-US-AvaMultilingualNeural": "en-US-EmmaMultilingualNeural",
    "en-US-EmmaMultilingualNeural": "en-US-AvaMultilingualNeural",
    "en-GB-RyanNeural": "en-US-BrianMultilingualNeural",
    "en-GB-SoniaNeural": "en-US-EmmaMultilingualNeural",
    "en-US-AriaNeural": "en-US-EmmaMultilingualNeural",
    "en-AU-WilliamMultilingualNeural": "en-GB-RyanNeural",
    "en-AU-WilliamNeural": "en-AU-WilliamMultilingualNeural",
}


def _normalize_edge_voice(voice: str) -> str:
    return LEGACY_VOICE_ALIASES.get(voice, voice)


def _is_voice_drop_error(exc: Exception) -> bool:
    return type(exc).__name__ in {"ConnectionClosedBeforeAudio", "NoAudioReceived"}


async def _close_connector(connector: object | None) -> None:
    if connector is not None:
        try:
            await connector.close()  # type: ignore[attr-defined]
        except Exception:
            pass


def _create_communicate(text: str, voice: str, rate: str) -> tuple[object, object | None]:
    import aiohttp
    import edge_tts

    norm_voice = _normalize_edge_voice(voice)
    sig = inspect.signature(edge_tts.Communicate.__init__)
    kwargs: dict[str, object] = {"voice": norm_voice, "rate": rate}
    connector: aiohttp.BaseConnector | None = None
    if "boundary" in sig.parameters:
        kwargs["boundary"] = "WordBoundary"
    if "connector" in sig.parameters:
        # Force IPv4 to avoid Windows 11 IPv6 blackhole stalls on some ISPs/VPNs.
        # Caller owns this connector (edge-tts sets connector_owner=False) and must close it.
        connector = aiohttp.TCPConnector(family=socket.AF_INET)
        kwargs["connector"] = connector
    if "connect_timeout" in sig.parameters:
        kwargs["connect_timeout"] = 8
    if "receive_timeout" in sig.parameters:
        kwargs["receive_timeout"] = 15
    if "max_retries" in sig.parameters:
        # Let edge_engine.py own retries/timeouts in one place so internal retries never collide
        # with asyncio.wait_for().
        kwargs["max_retries"] = 0
    return edge_tts.Communicate(text, **kwargs), connector


async def warmup_edge_tts(
    voice: str = "en-US-AndrewMultilingualNeural", timeout_sec: float = 20.0
) -> bool:
    """Silently run edge-tts's one-time cold DNS/DRM calibration in memory at startup."""
    global _edge_warmed_up
    if _edge_warmed_up:
        return True
    connector: object | None = None
    try:
        comm, connector = _create_communicate("ok", voice=voice, rate="+0%")

        async def _drain() -> bool:
            got_audio = False
            async for chunk in comm.stream():  # type: ignore[attr-defined]
                if chunk.get("type") == "audio" and chunk.get("data"):
                    got_audio = True
            return got_audio

        ok = await asyncio.wait_for(_drain(), timeout=timeout_sec)
        if ok:
            _edge_warmed_up = True
            logger.info("Edge Neural TTS warmed up and calibrated.")
            return True
    except Exception as exc:
        logger.debug("Edge TTS startup warmup skipped (%s: %s)", type(exc).__name__, exc)
    finally:
        await _close_connector(connector)
    return False


async def synthesize_edge_clip(
    sentence: SpokenSentence,
    output_path: Path,
    voice: str = "en-GB-RyanNeural",
    speed: float = 1.15,
    timeout_sec: float | None = None,
    max_attempts: int = 3,
) -> SynthesizedClip:
    """Synthesize one SpokenSentence via Edge Neural TTS with automatic retries on transient stalls."""
    global _edge_warmed_up
    norm_voice = _normalize_edge_voice(voice)
    rate_str = speed_to_edge_rate(speed)
    # Give healthy warm requests up to 16s (and cold first request up to 22s) so slow responses
    # aren't prematurely aborted before audio completes.
    eff_timeout = timeout_sec if timeout_sec is not None else (16.0 if _edge_warmed_up else 22.0)
    last_exc: Exception | None = None
    voice_drop_count = 0

    for attempt in range(1, max_attempts + 1):
        attempt_voice = norm_voice
        if attempt == max_attempts and voice_drop_count > 0:
            fallback = _EDGE_VOICE_FALLBACKS.get(norm_voice)
            if fallback and fallback != norm_voice:
                attempt_voice = fallback
                logger.info(
                    "Edge voice %s dropped connection (%d×); retrying online with fallback voice %s",
                    norm_voice,
                    voice_drop_count,
                    attempt_voice,
                )

        comm, connector = _create_communicate(
            sentence.spoken_text, voice=attempt_voice, rate=rate_str
        )
        raw_words: list[tuple[str, int, int]] = []
        audio_chunks: list[bytes] = []
        max_end_ms = 0

        async def _collect() -> None:
            nonlocal max_end_ms
            async for chunk in comm.stream():  # type: ignore[attr-defined]
                ctype = chunk.get("type")
                if ctype == "audio":
                    data = chunk.get("data")
                    if data:
                        audio_chunks.append(data)
                elif ctype == "WordBoundary":
                    text = str(chunk.get("text") or "")
                    offset_ticks = int(chunk.get("offset") or 0)
                    dur_ticks = int(chunk.get("duration") or 0)
                    start_ms = offset_ticks // 10_000
                    end_ms = max(start_ms + 30, (offset_ticks + dur_ticks) // 10_000)
                    if end_ms > max_end_ms:
                        max_end_ms = end_ms
                    raw_words.append((text, start_ms, end_ms))

        try:
            await asyncio.wait_for(_collect(), timeout=eff_timeout)
            if audio_chunks:
                _edge_warmed_up = True
                break
            last_exc = RuntimeError("Edge TTS returned empty audio stream")
            voice_drop_count += 1
        except Exception as exc:
            last_exc = exc
            if _is_voice_drop_error(exc):
                voice_drop_count += 1
            if attempt < max_attempts:
                logger.debug(
                    "Edge TTS attempt %d/%d failed (%s: %s); retrying fresh socket...",
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                    exc,
                )
                await asyncio.sleep(0.35 * attempt)
                continue
            raise
        finally:
            await _close_connector(connector)
    else:
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Edge TTS failed after retries")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(b"".join(audio_chunks))

    aligned = align_word_tokens(sentence.spoken_text, raw_words)
    words = [
        WordTiming(
            text=w_text,
            start_ms=s_ms,
            end_ms=e_ms,
            spoken_char_start=c0,
            spoken_char_end=c1,
        )
        for w_text, s_ms, e_ms, c0, c1 in aligned
    ]

    return SynthesizedClip(
        sentence_index=sentence.index,
        audio_path=str(output_path),
        duration_ms=max_end_ms,
        words=words,
        engine="edge",
        native_rate=speed,
    )
