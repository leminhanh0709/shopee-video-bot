"""Dub mode ("long"): read the burned-in Chinese subtitles (same as sub mode), Claude translates each line
and says whether a man or a woman speaks it, Vbee reads every line in a male/female voice at the moment
the line is on screen, the original sound stays underneath at low volume, Vietnamese subtitles on top."""
import json
import os
import re
import subprocess

import anthropic
import numpy as np

from . import config, render, tts, vietsub
from .vietsub import _heard

SR = tts.SR

PROMPT = """Bạn là người dịch và biên tập lời lồng tiếng video ngắn từ tiếng Trung sang tiếng Việt cho người xem Facebook Reels Việt Nam.
Dưới đây là các dòng chữ tiếng Trung đọc được (bằng OCR) trên video, kèm thời điểm hiện và vị trí (y: 0 = mép trên, 1 = mép dưới).
OCR có thể đọc sai vài chữ: hãy đoán đúng theo ngữ cảnh cả video.

YÊU CẦU:
- Mỗi dòng là lời một nhân vật nói (hoặc lời dẫn). Dịch thành câu nói tiếng Việt tự nhiên, đời thường, đúng giọng nhân vật.
- Bản dịch sẽ được ĐỌC THÀNH TIẾNG trong đúng khoảng thời gian dòng đó hiện, khoảng 4,5 tiếng/giây. Vì vậy số tiếng
  (âm tiết) của mỗi câu không nên vượt quá (thời lượng dòng × 4,5). Câu ngắn thì dịch gọn, bỏ chữ thừa, giữ đúng ý chính.
- Giữ đúng thông tin (số liệu, tên món, định lượng). Đơn vị đổi kiểu Việt (克 -> g, 毫升 -> ml).
- Đoán người nói là nam hay nữ theo ngữ cảnh hội thoại (ai hỏi ai đáp, cách xưng hô). Lời dẫn chuyện thì chọn giọng hợp nhất.
- Để TRỐNG bản dịch cho dòng KHÔNG phải lời nói: tên tài khoản, @id, watermark, tên app, chữ trên bao bì, thông báo cố định, chữ rác OCR.
{extra}
Các dòng (theo thứ tự thời gian):
{cues}

Trả lời ĐÚNG theo định dạng dưới đây, không giải thích gì thêm. Mỗi dòng sub một dòng "số|nam hoặc nu|bản dịch"
(dòng không cần đọc thì để "số||"):
TOMTAT: tóm tắt nội dung video 1 câu
CAPTION: caption bài đăng Facebook 1-2 câu trên 1 dòng, giọng chia sẻ tự nhiên, không chèn link, kèm 3-5 hashtag tiếng Việt
0|nu|bản dịch dòng 0
1|nam|bản dịch dòng 1
..."""


def translate(cues, rewrite_note=None, previous=None, heard=False):
    """Adds "vi" and "gender" ('nam' | 'nu') to each cue; returns (cues, post_caption, summary)."""
    rows = "\n".join(f'{i}. [{c["start"]:.1f}s-{c["end"]:.1f}s ({c["end"] - c["start"]:.1f}s), y={c["y_top"]:.2f}] {c["zh"]}'
                     for i, c in enumerate(cues))
    extra = ""
    if previous:
        extra += ("\nBản trước (đang sửa lại bản này):\n"
                  + "\n".join(f'{i}|{c.get("gender", "")}|{c.get("vi", "")}' for i, c in enumerate(previous)) + "\n")
    if rewrite_note:
        extra += f"YÊU CẦU SỬA CỦA CHỦ PAGE: {rewrite_note}\n"
    elif previous:
        extra += "Hãy dịch lại theo cách khác, tự nhiên và cuốn hơn bản trước.\n"
    client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    prompt = _heard(PROMPT.format(extra=extra, cues=rows), heard)
    vi = {}
    for _ in range(2):
        msg = client.messages.create(model=config.CLAUDE_MODEL, max_tokens=16000,
                                     messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        vi, caption, summary = {}, "", ""
        for line in text.splitlines():
            line = line.strip()
            m = re.match(r"^(\d+)\s*[|｜]\s*([^|｜]*)[|｜]\s*(.*)$", line)
            if m:
                g = "nu" if m.group(2).strip().lower() in ("nu", "nữ", "f", "female") else "nam"
                vi[int(m.group(1))] = (g, m.group(3).strip())
            elif line.upper().startswith("CAPTION:"):
                caption = line.split(":", 1)[1].strip()
            elif line.upper().startswith("TOMTAT:"):
                summary = line.split(":", 1)[1].strip()
        if vi:
            break
    if not vi:
        raise RuntimeError("Claude dịch lời lồng tiếng không ra kết quả, bấm Thử lại giúp tao")
    for i, c in enumerate(cues):
        c["gender"], c["vi"] = vi.get(i, ("nam", ""))
    return cues, caption, summary


# ---------------- voice track ----------------
def _tempo(x, factor):
    """Speed speech up without changing pitch (ffmpeg atempo)."""
    if factor <= 1.01:
        return x
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "pipe:0",
                        "-af", f"atempo={factor:.3f}", "-f", "f32le", "-ar", str(SR), "-ac", "1", "pipe:1"],
                       input=x.astype(np.float32).tobytes(), capture_output=True, check=True)
    return np.frombuffer(p.stdout, np.float32)


def voice_track(cues, total, path):
    """Read every line and place it when it appears on screen. A line longer than its slot (until the next
    spoken line) is sped up, at most 1.5x; if still too long, the next line waits a little."""
    male = config.VBEE_VOICE_MALE
    spoken = [c for c in cues if c.get("vi")]
    n = int(total * SR) + 1
    mix = np.zeros(n, np.float32)
    free_at = 0.0
    for k, c in enumerate(spoken):
        a = tts.speak(c["vi"], voice=config.VBEE_VOICE_FEMALE if c.get("gender") == "nu" else male)
        start = max(c["start"], free_at + 0.05)
        nxt = spoken[k + 1]["start"] if k + 1 < len(spoken) else total
        slot = max(0.4, nxt - start - 0.05)
        a = _tempo(a, min(1.5, len(a) / SR / slot))
        o = int(start * SR)
        seg = a[:max(0, n - o)]
        mix[o:o + len(seg)] += seg
        free_at = start + len(a) / SR
    peak = np.abs(mix).max() or 1.0
    (mix / peak * 0.95).astype(np.float32).tofile(path)


# ---------------- render ----------------
def render_video(src, plan, workdir, out_path, seed=0):
    T = plan["end_cut"]
    cut = os.path.join(workdir, "cut.mp4")
    render._run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-t", f"{T + 0.5:.3f}", "-an", "-c:v", "copy", cut])
    base = os.path.join(workdir, "base.mp4")
    render._base(cut, plan, base, seed)          # same text hiding + visual variation as the other modes
    os.remove(cut)
    ass = os.path.join(workdir, "subs.ass")
    vietsub._write_ass(ass, plan["cues"], plan["_ymap"])
    voice = os.path.join(workdir, "mix.f32")
    voice_track(plan["cues"], T, voice)
    vf = f"subtitles='{ass.replace(':', chr(92) + ':')}':fontsdir='{config.FONT_DIR}'"
    fade = min(0.8, T / 4)
    args = ["ffmpeg", "-y", "-loglevel", "error", "-i", base, "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", voice]
    if vietsub._has_audio(src):                   # original sound turned down under the Vietnamese voice
        args += ["-i", src, "-filter_complex",
                 f"[0:v]{vf}[v];[2:a]volume={config.DUB_ORIGINAL_VOLUME:.3f},aresample=44100[bg];"
                 f"[1:a]aresample=44100,volume=1.0[vo];[bg][vo]amix=inputs=2:duration=first:normalize=0,"
                 f"alimiter=limit=0.95,afade=t=out:st={max(0, T - fade):.3f}:d={fade:.3f}[a]"]
    else:
        args += ["-filter_complex", f"[0:v]{vf}[v];[1:a]aresample=44100[a]"]
    args += ["-map", "[v]", "-map", "[a]", "-t", f"{T:.3f}", "-c:v", "libx264", "-preset", "medium", "-crf", "21",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out_path]
    render._run(args)
    try:
        os.remove(base)
    except OSError:
        pass


# ---------------- Telegram ----------------
def buttons(job_id):
    return json.dumps({"inline_keyboard": [
        [{"text": "✅ Duyệt & đăng", "callback_data": f"ok:{job_id}"}],
        [{"text": "✏️ Sửa lời", "callback_data": f"re:{job_id}"},
         {"text": "🗑 Bỏ", "callback_data": f"no:{job_id}"}],
    ]})


def caption(job, plan):
    links = job["product_link"]
    lines = [f"🎬 #{job['id']} · {job['name']}  (chế độ lồng tiếng)",
             "🔗 Link:" + ("\n" + "\n".join(f"  • {l}" for l in links.splitlines()) if links
                          else " CHƯA CÓ – reply tin này bằng link Shopee (tối đa 3, mỗi link 1 dòng)"),
             f"📝 Caption: {plan.get('post_caption', '')}",
             "", "🎙 Lời lồng tiếng (👨 nam · 👩 nữ):"]
    for i, c in enumerate(plan["cues"]):
        if c.get("vi"):
            lines.append(f"{i}. [{c['start']:.0f}s] {'👩' if c.get('gender') == 'nu' else '👨'} {c['vi']}")
    lines += ["", "Câu nào chưa ổn thì reply tin này, ví dụ: 'câu 3 đọc là ...', 'câu 5 là giọng nữ', 'nói tự nhiên hơn'."]
    return "\n".join(lines)


ASK = ("✏️ Video #{id}: lời lồng tiếng chỗ nào chưa ổn?\n"
       "Gõ góp ý vào đây là được, không cần reply. Ví dụ:\n"
       "• câu 3 đọc là: trộn đều rồi để nghỉ 10 phút\n"
       "• câu 5 là giọng nữ\n"
       "• nói tự nhiên hơn, câu ngắn lại\n\n"
       "Gõ \"tự do\" để bot dịch lại kiểu khác · gõ /huy để hủy.")
