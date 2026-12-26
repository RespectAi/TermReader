"""Offline Windows SAPI5 TTS fallback with real WAV synthesis and word-boundary timestamps."""

from __future__ import annotations

import logging
import re
import struct
import wave
from pathlib import Path

from term_reader.text.cleaner import SpokenSentence
from term_reader.tts.models import SynthesizedClip, WordTiming, speed_to_sapi_rate

logger = logging.getLogger(__name__)

# SAPI5 constants
SSFM_CREATE_FOR_WRITE = 3
SVSF_DEFAULT = 0
SVSF_ASYNC = 1
SVE_WORD_BOUNDARY = 1 << 5  # 32
ONECORE_VOICES_KEY = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"


def _wav_duration_ms(wav_path: Path) -> tuple[int, int]:
    """Return (duration_ms, bytes_per_second) from a WAV header."""
    with wave.open(str(wav_path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate() or 22050
        channels = wf.getnchannels() or 1
        sampwidth = wf.getsampwidth() or 2
        bps = rate * channels * sampwidth
        dur_ms = int(round((frames / float(rate)) * 1000.0))
        return dur_ms, max(bps, 1)


def _estimate_word_timings(spoken_text: str, duration_ms: int) -> list[WordTiming]:
    """Fallback proportional word timing if SAPI COM events aren't emitted for a voice."""
    matches = list(re.finditer(r"\S+", spoken_text))
    if not matches or duration_ms <= 0:
        return []
    weights = [max(len(m.group(0)), 2) for m in matches]
    total_w = float(sum(weights))
    cur_ms = 0.0
    out: list[WordTiming] = []
    for m, w in zip(matches, weights):
        seg = (w / total_w) * duration_ms
        start_ms = int(round(cur_ms))
        cur_ms += seg
        end_ms = max(start_ms + 30, int(round(cur_ms)))
        out.append(
            WordTiming(
                text=m.group(0),
                start_ms=start_ms,
                end_ms=end_ms,
                spoken_char_start=m.start(),
                spoken_char_end=m.end(),
            )
        )
    return out


def list_sapi_voices() -> list[str]:
    """Return installed Windows SAPI5 voice descriptions."""
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:
        voice = comtypes.client.CreateObject("SAPI.SpVoice")
        tokens = voice.GetVoices()
        names: list[str] = []
        for i in range(tokens.Count):
            try:
                names.append(str(tokens.Item(i).GetDescription()))
            except Exception:
                continue
        return names
    except Exception:
        return []
    finally:
        comtypes.CoUninitialize()


def _select_best_offline_voice(voice: object, preferred_locale: str) -> None:
    """Prefer Windows 11 Natural/OneCore voices (George/Susan/Hazel) over legacy SAPI5 Desktop."""
    import comtypes.client

    want_uk = "gb" in preferred_locale.lower()

    # 1. Try modern Windows 11 OneCore / Natural voice tokens first
    try:
        cat = comtypes.client.CreateObject("SAPI.SpObjectTokenCategory")
        cat.SetId(ONECORE_VOICES_KEY, False)
        tokens = cat.EnumerateTokens()
        best_tok = None
        best_rank = -1
        for i in range(tokens.Count):
            tok = tokens.Item(i)
            desc = str(tok.GetDescription()).lower()
            rank = 0
            if "natural" in desc:
                rank += 100
            if want_uk and ("george" in desc or "susan" in desc or "ryan" in desc or "libby" in desc):
                rank += 40
            elif not want_uk and ("aria" in desc or "guy" in desc or "mark" in desc or "david" in desc):
                rank += 40
            elif "george" in desc or "susan" in desc:
                rank += 25
            elif "hazel" in desc:
                rank += 15
            if rank > best_rank:
                best_rank = rank
                best_tok = tok
        if best_tok is not None:
            voice.Voice = best_tok  # type: ignore[attr-defined]
            return
    except Exception:
        pass

    # 2. Fallback to standard SAPI5 Desktop voices
    try:
        tokens = voice.GetVoices()  # type: ignore[attr-defined]
        for i in range(tokens.Count):
            tok = tokens.Item(i)
            desc = str(tok.GetDescription()).lower()
            if want_uk and ("hazel" in desc or "george" in desc or "susan" in desc or "great britain" in desc):
                voice.Voice = tok  # type: ignore[attr-defined]
                return
            if not want_uk and ("david" in desc or "zira" in desc or "mark" in desc or "united states" in desc):
                voice.Voice = tok  # type: ignore[attr-defined]
                return
    except Exception:
        pass


def _parse_wav_evnt_word_boundaries(
    wav_path: Path, spoken_text: str, bps: int, dur_ms: int
) -> list[WordTiming]:
    """Extract exact millisecond SPEI_WORD_BOUNDARY timings from SAPI5's WAV 'EVNT' RIFF chunk.

    When SpFileStream.Open(..., DoEvents=True) is used, SAPI5/OneCore writes every
    SPSERIALIZEDEVENT (including hardware-accurate byte offsets for every spoken word,
    number expansion, acronym, and pause) into a trailing RIFF 'EVNT' chunk.
    """
    data = wav_path.read_bytes()
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return []

    pos = 12
    evnt = b""
    while pos + 8 <= len(data):
        cid = data[pos : pos + 4]
        csz = struct.unpack_from("<I", data, pos + 4)[0]
        if cid == b"EVNT":
            evnt = data[pos + 8 : pos + 8 + csz]
            break
        pos += 8 + csz + (csz & 1)

    if not evnt:
        return []

    raw_spans: list[tuple[int, int, int]] = []  # (start_ms, char_pos, char_len)
    off = 0
    src_len = len(spoken_text)
    while off + 24 <= len(evnt):
        eid, ptype, _snum, aoff, p1, p2 = struct.unpack_from("<HHIQII", evnt, off)
        off += 24
        if ptype in (1, 2, 3, 4):
            # SAPI5 pads variable-length serialized event payloads to a 4-byte boundary
            off += (p1 + 3) & ~3
        if eid == 5:  # SPEI_WORD_BOUNDARY: p1 = char length (wParam), p2 = char offset (lParam)
            t_ms = int(round((aoff / float(bps)) * 1000.0))
            c0 = max(0, min(int(p2), src_len))
            c1 = max(c0, min(c0 + int(p1), src_len))
            if c1 > c0 and spoken_text[c0:c1].strip():
                # Merge repeated sub-word firings on the exact same source span
                # (e.g. "166" fires 5 times for "one hundred and sixty six" -> keep first start_ms)
                if raw_spans and raw_spans[-1][1] == c0 and raw_spans[-1][2] == (c1 - c0):
                    continue
                raw_spans.append((t_ms, c0, c1 - c0))

    if not raw_spans:
        return []

    words: list[WordTiming] = []
    for idx, (start_ms, c0, clen) in enumerate(raw_spans):
        if idx + 1 < len(raw_spans):
            end_ms = max(start_ms + 30, raw_spans[idx + 1][0])
        else:
            end_ms = max(start_ms + 30, dur_ms)
        words.append(
            WordTiming(
                text=spoken_text[c0 : c0 + clen],
                start_ms=start_ms,
                end_ms=end_ms,
                spoken_char_start=c0,
                spoken_char_end=c0 + clen,
            )
        )
    return words


def synthesize_sapi_clip(
    sentence: SpokenSentence,
    output_path: Path,
    preferred_locale: str = "en-GB",
    speed: float = 1.15,
) -> SynthesizedClip:
    """Synthesize a SpokenSentence offline via Windows OneCore/SAPI5 with exact EVNT word timings."""
    import comtypes
    import comtypes.client

    output_path.parent.mkdir(parents=True, exist_ok=True)
    comtypes.CoInitialize()

    try:
        voice = comtypes.client.CreateObject("SAPI.SpVoice")
        _select_best_offline_voice(voice, preferred_locale)
        voice.Rate = speed_to_sapi_rate(speed)

        stream = comtypes.client.CreateObject("SAPI.SpFileStream")
        # DoEvents=True writes exact SPEI_WORD_BOUNDARY byte offsets into the WAV 'EVNT' chunk!
        stream.Open(str(output_path), SSFM_CREATE_FOR_WRITE, True)
        try:
            voice.AudioOutputStream = stream
            voice.Speak(sentence.spoken_text, SVSF_DEFAULT)
        finally:
            stream.Close()

        dur_ms, bps = _wav_duration_ms(output_path)
        words = _parse_wav_evnt_word_boundaries(output_path, sentence.spoken_text, bps, dur_ms)
        if not words:
            words = _estimate_word_timings(sentence.spoken_text, dur_ms)

        return SynthesizedClip(
            sentence_index=sentence.index,
            audio_path=str(output_path),
            duration_ms=dur_ms,
            words=words,
            engine="sapi",
            native_rate=speed,
        )
    finally:
        comtypes.CoUninitialize()
