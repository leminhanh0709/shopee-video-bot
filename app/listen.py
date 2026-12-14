"""Get what people SAY in the video (with timing) using Groq's hosted Whisper. ~1 minute instead of the
15-25 minutes it takes to OCR every frame. Falls back to reading on-screen subtitles when nobody speaks."""
import os
import subprocess
import time

import requests

from . import config

URL = "https://api.groq.com/openai/v1/audio/transcriptions"


def enabled():
    return bool(config.GROQ_API_KEY)


def _audio(src, workdir, end_cut):
    path = os.path.join(workdir, "speech.mp3")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-t", f"{end_cut:.3f}", "-i", src, "-vn", "-ac", "1",
                    "-ar", "16000", "-b:a", "48k", path], check=True)
    return path


def transcribe(src, workdir, end_cut, y_mid=0.72, line_h=0.035):
    """Returns cues like textdetect.read_subs: [{"start","end","zh","y_top","y_bottom","line_h"}],
    placed at y_mid (the on-screen subtitle line if there is one). [] when nothing is said."""
    path = _audio(src, workdir, end_cut)
    last = None
    for attempt in range(4):
        with open(path, "rb") as f:
            r = requests.post(URL, headers={"Authorization": f"Bearer {config.GROQ_API_KEY}"},
                              files={"file": ("speech.mp3", f, "audio/mpeg")},
                              data={"model": config.GROQ_MODEL, "language": "zh", "temperature": "0",
                                    "response_format": "verbose_json"}, timeout=300)
        if r.status_code == 200:
            break
        last = f"Groq lỗi {r.status_code}: {r.text[:300]}"
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(20 * (attempt + 1))
            continue
        raise RuntimeError(last)
    else:
        raise RuntimeError(last)
    try:
        os.remove(path)
    except OSError:
        pass
    cues = []
    for s in r.json().get("segments", []):
        text = (s.get("text") or "").strip()
        if not text or s.get("no_speech_prob", 0) > 0.6 or s.get("avg_logprob", 0) < -1.2:
            continue                                  # music / silence that Whisper "heard" as words
        a, z = float(s["start"]), min(float(s["end"]), end_cut)
        if z - a < 0.2:
            continue
        cues.append({"start": round(a, 2), "end": round(z, 2), "zh": text,
                     "y_top": y_mid - line_h / 2, "y_bottom": y_mid + line_h / 2, "line_h": line_h})
    return cues


def worth_it(cues):
    """Enough speech to build the video from? (a few words over music doesn't count)"""
    return len(cues) >= 2 and sum(len(c["zh"]) for c in cues) >= 12
