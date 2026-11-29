"""Find burned-in foreign (Chinese/Japanese/Korean) text with OCR so we know exactly where to hide it.
Much more precise than asking the LLM to guess positions."""
import os
import re
import subprocess

FOREIGN = re.compile(r"[぀-ヿ㐀-鿿가-힯＀-￯]")
_engine = None


def _ocr():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR()
    return _engine


def detect(src, workdir, end_cut, max_samples=100):
    """Returns (bands, title_card_time).
    bands: list of dicts, most subtitle-like first:
      y_top, y_bottom, x_left, x_right (0..1 of frame), weight (frames seen),
      windows [(t0, t1), ...] = when the text is on screen (source seconds), always (bool).
    title_card_time: start of a dense text card near the end (to cut), or None."""
    d = os.path.join(workdir, "ocr")
    os.makedirs(d, exist_ok=True)
    step = max(0.5, end_cut / max_samples)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-t", f"{end_cut:.3f}", "-i", src,
                    "-vf", f"fps=1/{step},scale=540:-2", os.path.join(d, "f%03d.jpg")], check=True)
    files = sorted(f for f in os.listdir(d) if f.endswith(".jpg"))
    eng = _ocr()
    boxes, title_t = [], None
    for i, f in enumerate(files):
        p = os.path.join(d, f)
        res, _ = eng(p)
        w, h = _size(p)
        t = (i + 0.5) * step
        found = []
        for box, txt, score in (res or []):
            if float(score) < 0.4 or not FOREIGN.search(txt):
                continue
            xs = [pt[0] for pt in box]; ys = [pt[1] for pt in box]
            found.append((min(ys) / h, max(ys) / h, min(xs) / w, max(xs) / w, t))
        if len(found) >= 5:                 # wall of text = title/recipe card
            if t > end_cut * 0.7 and title_t is None:
                title_t = max(0.5, t - step)
            continue
        boxes += found

    # group boxes that sit on the same text line (similar vertical centre and height)
    bands = []
    for y0, y1, x0, x1, t in sorted(boxes):
        c, hh = (y0 + y1) / 2, y1 - y0
        for b in bands:
            if abs(b["c"] - c) <= 0.02 and abs(b["h"] - hh) <= 0.03:
                b["y0"] = min(b["y0"], y0); b["y1"] = max(b["y1"], y1)
                b["x0"] = min(b["x0"], x0); b["x1"] = max(b["x1"], x1); b["ts"].add(t)
                break
        else:
            bands.append({"c": c, "h": hh, "y0": y0, "y1": y1, "x0": x0, "x1": x1, "ts": {t}})
    n_frames = max(1, len(files))
    out = []
    for b in bands:
        ts = sorted(b["ts"])
        wins = []
        for t in ts:                                   # visible from half a step before to a step after
            a, z = max(0.0, t - step), min(end_cut, t + step)
            if wins and a <= wins[-1][1] + 6.0:     # bridge short gaps (OCR misses faint frames)
                wins[-1][1] = z
            else:
                wins.append([a, z])
        out.append({"y_top": max(0.0, b["y0"] - 0.012), "y_bottom": min(1.0, b["y1"] + 0.012),
                    "x_left": max(0.0, b["x0"] - 0.03), "x_right": min(1.0, b["x1"] + 0.03),
                    "weight": len(ts), "windows": [tuple(x) for x in wins],
                    # watermarks/channel names: small, keep reappearing, OCR misses faint frames -> hide all video
                    "always": len(ts) >= 0.25 * n_frames or (len(ts) >= 8 and b["y1"] - b["y0"] <= 0.08)})
    # put the band that looks most like a subtitle line first (thin + frequent); our subtitles go there
    out.sort(key=lambda b: -(b["weight"] * (1.0 if b["y_bottom"] - b["y_top"] <= 0.09 else 0.3)))
    return out[:8], title_t


def _size(path):
    from PIL import Image
    with Image.open(path) as im:
        return im.size


# ---------------- sub mode: READ the burned-in Chinese subtitles (text + timing) ----------------
def read_subs(src, workdir, end_cut, fps=3.0, width=640):
    """Dense OCR to get what the foreign text says and when.
    Returns cues sorted by time: [{"start", "end", "zh", "y_top", "y_bottom", "line_h"}] (y in 0..1 of frame).
    Lines stacked right above each other in one frame are joined into one block (2-line subtitles)."""
    import difflib
    from collections import Counter
    d = os.path.join(workdir, "ocr_sub")
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):
        os.remove(os.path.join(d, f))
    step = 1.0 / fps
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-t", f"{end_cut:.3f}", "-i", src,
                    "-vf", f"fps={fps},scale={width}:-2", "-q:v", "3", os.path.join(d, "f%04d.jpg")], check=True)
    files = sorted(f for f in os.listdir(d) if f.endswith(".jpg"))
    eng = _ocr()
    frames = []                                      # per frame: list of blocks
    for i, f in enumerate(files):
        p = os.path.join(d, f)
        res, _ = eng(p)
        w, h = _size(p)
        lines = []
        for box, txt, score in (res or []):
            if float(score) < 0.5 or not FOREIGN.search(txt):
                continue
            ys = [pt[1] / h for pt in box]; xs = [pt[0] / w for pt in box]
            lines.append({"y0": min(ys), "y1": max(ys), "x0": min(xs), "x1": max(xs), "txt": txt.strip()})
        lines.sort(key=lambda l: l["y0"])
        blocks = []
        for l in lines:
            lh = l["y1"] - l["y0"]
            b = blocks[-1] if blocks else None
            if (b and l["y0"] - b["y1"] <= 0.6 * lh and abs(b["lh"] - lh) <= 0.4 * lh
                    and min(b["x1"], l["x1"]) > max(b["x0"], l["x0"])):
                b["y1"] = l["y1"]; b["x0"] = min(b["x0"], l["x0"]); b["x1"] = max(b["x1"], l["x1"])
                b["txt"] += " " + l["txt"]
            else:
                blocks.append(dict(l, lh=lh))
        frames.append(((i + 0.5) * step, blocks))

    # track each screen position over time and cut it into cues whenever the text changes
    tracks = []                                      # {"yb", "lh", "cur": cue or None, "miss": int}
    cues = []

    def close(tr):
        c = tr["cur"]
        if c:
            txt = Counter(c["texts"]).most_common(1)[0][0]
            cues.append({"start": round(max(0.0, c["t0"] - step / 2), 2), "end": round(min(end_cut, c["t1"] + step / 2), 2),
                         "zh": txt, "y_top": c["y0"], "y_bottom": c["y1"], "line_h": tr["lh"]})
        tr["cur"] = None

    for t, blocks in frames:
        seen = set()
        for b in blocks:
            tr = next((x for x in tracks if id(x) not in seen and abs(x["yb"] - b["y1"]) <= 0.025
                       and abs(x["lh"] - b["lh"]) <= 0.03), None)
            if tr is None:
                tr = {"yb": b["y1"], "lh": b["lh"], "cur": None, "miss": 0}
                tracks.append(tr)
            seen.add(id(tr))
            tr["miss"] = 0
            c = tr["cur"]
            if c and difflib.SequenceMatcher(None, c["texts"][-1], b["txt"]).ratio() >= 0.55:
                c["t1"] = t; c["texts"].append(b["txt"])
                c["y0"] = min(c["y0"], b["y0"]); c["y1"] = max(c["y1"], b["y1"])
            else:
                close(tr)
                tr["cur"] = {"t0": t, "t1": t, "texts": [b["txt"]], "y0": b["y0"], "y1": b["y1"]}
        for tr in tracks:
            if id(tr) not in seen and tr["cur"]:
                tr["miss"] += 1
                if tr["miss"] > 1:                   # allow one missed frame (OCR blink)
                    close(tr)
    for tr in tracks:
        close(tr)
    cues = [c for c in cues if c["end"] - c["start"] >= 0.3]
    cues.sort(key=lambda c: (c["start"], c["y_top"]))
    return cues
