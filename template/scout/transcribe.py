"""Расшифровка вебинара: видео → текст с таймкодами (Whisper на своём сервере, без облаков).

Результат в папке webinar/:
- transcript.txt  — абзацы по минуте: «[00:41:05] текст…» (удобно читать и искать)
- transcript.srt  — субтитры (открываются в любом плеере вместе с видео)
- transcript.json — все фрагменты со временем начала/конца (для панели и для отчёта)
"""
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("scout.transcribe")

MODEL = os.getenv("WHISPER_MODEL", "small")  # small — быстро; large-v3-turbo — точнее, но в 4 раза дольше
THREADS = int(os.getenv("WHISPER_THREADS", str(max(1, (os.cpu_count() or 4) - 1))))
CHUNK_SEC = 600  # расшифровываем кусками по 10 минут — так видно прогресс и не нужна вся память сразу

_lock = threading.Lock()  # расшифровка тяжёлая — по одной за раз
_model = None


def _ts(sec: float, srt: bool = False) -> str:
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    if srt:
        return f"{h:02d}:{m:02d}:{s:02d},{int((sec % 1) * 1000):03d}"
    return f"{h:02d}:{m:02d}:{s:02d}"


def _ffmpeg() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _duration(video: Path) -> float:
    r = subprocess.run([_ffmpeg(), "-i", str(video)], capture_output=True, text=True, errors="replace")
    for line in r.stderr.splitlines():
        if "Duration:" in line:
            h, m, s = line.split("Duration:")[1].split(",")[0].strip().split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    return 0.0


def _audio_chunk(video: Path, start: float, length: float) -> np.ndarray:
    """Кусок звука 16 кГц моно — читаем через ffmpeg (PyAV у Whisper капризный)."""
    raw = subprocess.run([_ffmpeg(), "-loglevel", "error", "-ss", str(start), "-t", str(length), "-i", str(video),
                          "-vn", "-f", "s16le", "-ac", "1", "-ar", "16000", "-"], capture_output=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768


def _get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=THREADS)
    return _model


def transcribe(video: Path, on_progress=None) -> dict:
    """Блокирующая функция — вызывать из потока (asyncio.to_thread)."""
    out = video.parent
    state_path = out / "transcript_state.json"

    def state(**kw):
        s = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        s.update(kw)
        state_path.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        if on_progress:
            on_progress(s)

    with _lock:
        total = _duration(video)
        state(status="running", model=MODEL, progress=0, duration=total, started=time.time())
        model = _get_model()
        segments, t0 = [], time.time()
        pos = 0.0
        while pos < total:
            audio = _audio_chunk(video, pos, CHUNK_SEC)
            if not len(audio):
                break
            segs, _ = model.transcribe(audio, language="ru", vad_filter=True, beam_size=1)
            for s in segs:
                text = s.text.strip()
                if text:
                    segments.append({"start": round(pos + s.start, 2), "end": round(pos + s.end, 2), "text": text})
            pos += CHUNK_SEC
            done = min(pos, total)
            speed = done / max(time.time() - t0, 1)
            state(progress=round(done / total * 100), eta_min=round((total - done) / speed / 60))

        # transcript.json / .srt / .txt
        (out / "transcript.json").write_text(json.dumps(segments, ensure_ascii=False, indent=1), encoding="utf-8")
        srt = [f"{i}\n{_ts(s['start'], True)} --> {_ts(s['end'], True)}\n{s['text']}\n" for i, s in enumerate(segments, 1)]
        (out / "transcript.srt").write_text("\n".join(srt), encoding="utf-8")
        paras, cur, cur_start = [], [], None
        for s in segments:
            if cur_start is None:
                cur_start = s["start"]
            cur.append(s["text"])
            if s["end"] - cur_start >= 60:  # абзац ≈ минута речи
                paras.append(f"[{_ts(cur_start)}] {' '.join(cur)}")
                cur, cur_start = [], None
        if cur:
            paras.append(f"[{_ts(cur_start)}] {' '.join(cur)}")
        (out / "transcript.txt").write_text("\n\n".join(paras), encoding="utf-8")

        state(status="done", progress=100, segments=len(segments), took_min=round((time.time() - t0) / 60))
        log.info("Расшифровано %s: %d фрагментов за %d мин", video, len(segments), (time.time() - t0) / 60)
        return {"segments": len(segments)}
