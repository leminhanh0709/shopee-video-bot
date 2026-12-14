"""Sub mode: keep the original sound, read the burned-in Chinese subtitles with OCR, have Claude
translate them, hide the Chinese text and put the Vietnamese line in the same place at the same time."""
import json
import os
import re
import subprocess

import anthropic

from . import claude_script, config, render

PROMPT = """Bạn là người dịch phụ đề video ngắn bán hàng từ tiếng Trung sang tiếng Việt cho người xem Facebook Reels Việt Nam.
Dưới đây là các dòng chữ tiếng Trung đọc được (bằng OCR) trên video, kèm thời điểm hiện và vị trí (y: 0 = mép trên, 1 = mép dưới).
OCR có thể đọc sai vài chữ: hãy đoán đúng theo ngữ cảnh cả video.

YÊU CẦU:
- Dịch tự nhiên như người Việt nói, câu ngắn gọn, dễ đọc kịp trong thời gian dòng đó hiện. Không dịch word-by-word.
- Giữ đúng ý và đúng thông tin kỹ thuật (định lượng, thời gian, nhiệt độ, số liệu). Không thêm công dụng, không thêm lời quảng cáo.
- Đơn vị đổi sang kiểu Việt (克 -> g, 毫升 -> ml, 分钟 -> phút).
- Để TRỐNG bản dịch cho những dòng KHÔNG phải lời thoại/phụ đề: tên tài khoản, @id, watermark, tên app (抖音...), chữ in trên bao bì sản phẩm, chữ rác do OCR đọc nhầm.
- Dòng tiêu đề lớn (nếu có) thì dịch thành tiêu đề tiếng Việt ngắn, hấp dẫn.
{extra}
Các dòng (theo thứ tự thời gian):
{cues}

Trả lời ĐÚNG theo định dạng dưới đây, không giải thích gì thêm, mỗi dòng sub một dòng "số|bản dịch"
(để trống phía sau dấu | nếu dòng đó không cần dịch):
TOMTAT: tóm tắt nội dung video 1 câu
CAPTION: caption bài đăng Facebook 1-2 câu trên 1 dòng, giọng chia sẻ mẹo tự nhiên, không chèn link, kèm 3-5 hashtag tiếng Việt
0|bản dịch dòng 0
1|bản dịch dòng 1
..."""


def translate(cues, rewrite_note=None, previous=None, heard=False):
    """Adds "vi" to each cue (in place) and returns (cues, post_caption, summary)."""
    rows = "\n".join(f'{i}. [{c["start"]:.1f}s-{c["end"]:.1f}s, y={c["y_top"]:.2f}] {c["zh"]}' for i, c in enumerate(cues))
    extra = ""
    if previous:
        extra += ("\nBản dịch trước (đang sửa lại bản này):\n"
                  + "\n".join(f'{i}. {c.get("vi", "")}' for i, c in enumerate(previous)) + "\n")
    if rewrite_note:
        extra += f"YÊU CẦU SỬA CỦA CHỦ PAGE: {rewrite_note}\n"
    elif previous:
        extra += "Hãy dịch lại theo cách khác, tự nhiên và cuốn hơn bản trước.\n"
    client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    prompt = _heard(PROMPT.format(extra=extra, cues=rows), heard)
    for attempt in range(2):                      # plain "number|text" lines: quotes/symbols can't break it
        msg = client.messages.create(model=config.CLAUDE_MODEL, max_tokens=16000,
                                     messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        vi, caption, summary = {}, "", ""
        for line in text.splitlines():
            line = line.strip()
            m = re.match(r"^(\d+)\s*[|｜]\s*(.*)$", line)
            if m:
                vi[int(m.group(1))] = m.group(2).strip()
            elif line.upper().startswith("CAPTION:"):
                caption = line.split(":", 1)[1].strip()
            elif line.upper().startswith("TOMTAT:"):
                summary = line.split(":", 1)[1].strip()
        if vi:
            break
    if not vi:
        raise RuntimeError("Claude dịch sub không ra kết quả, bấm Thử lại giúp tao")
    for i, c in enumerate(cues):
        c["vi"] = vi.get(i, "")
    return cues, caption, summary


def _heard(prompt, heard):
    if not heard:
        return prompt
    return (prompt.replace("các dòng chữ tiếng Trung đọc được (bằng OCR) trên video",
                           "các câu tiếng Trung nghe được (máy nghe tự động) từ lời nói trong video")
                  .replace("OCR có thể đọc sai vài chữ", "Máy nghe có thể nghe sai vài chữ hoặc nghe nhầm tiếng nhạc thành lời"))


# ---------------- render ----------------
def _has_audio(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout
    return bool(out.strip())


def _write_ass(path, cues, ymap):
    z, hc, off = ymap
    ev = []
    for c in cues:
        if not c.get("vi"):
            continue
        y = int(((((c["y_top"] + c["y_bottom"]) / 2) - 0.5) * z + 0.5) * hc + off)
        y = min(max(y, 160), render.H - 160)
        fs = int(min(78, max(56, c["line_h"] * z * hc * 1.1)))
        ev.append(f"Dialogue: 2,{render._ass_time(c['start'])},{render._ass_time(c['end'])},Sub,,0,0,0,,"
                  f"{{\\an5\\pos(540,{y})\\fs{fs}}}{render._esc(c['vi'])}")
    with open(path, "w", encoding="utf-8") as f:
        f.write(render.ASS_HEAD + "\n".join(ev) + "\n")


def render_video(src, plan, workdir, out_path, seed=0):
    T = plan["end_cut"]
    cut = os.path.join(workdir, "cut.mp4")
    render._run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-t", f"{T + 0.5:.3f}", "-an", "-c:v", "copy", cut])
    base = os.path.join(workdir, "base.mp4")
    render._base(cut, plan, base, seed)          # same text hiding + visual variation as the other modes
    os.remove(cut)
    ass = os.path.join(workdir, "subs.ass")
    _write_ass(ass, plan["cues"], plan["_ymap"])
    vf = f"subtitles='{ass.replace(':', chr(92) + ':')}':fontsdir='{config.FONT_DIR}'"
    args = ["ffmpeg", "-y", "-loglevel", "error", "-i", base, "-i", src, "-vf", vf, "-map", "0:v"]
    if _has_audio(src):                           # keep the ORIGINAL sound
        fade = min(0.8, T / 4)
        args += ["-map", "1:a:0", "-af", f"afade=t=out:st={max(0, T - fade):.3f}:d={fade:.3f}",
                 "-c:a", "aac", "-b:a", "192k"]
    args += ["-t", f"{T:.3f}", "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", out_path]
    render._run(args)
    try:
        os.remove(base)
    except OSError:
        pass


# ---------------- Telegram ----------------
def buttons(job_id):
    return json.dumps({"inline_keyboard": [
        [{"text": "✅ Duyệt & đăng", "callback_data": f"ok:{job_id}"}],
        [{"text": "✏️ Sửa sub", "callback_data": f"re:{job_id}"},
         {"text": "🗑 Bỏ", "callback_data": f"no:{job_id}"}],
    ]})


def caption(job, plan):
    links = job["product_link"]
    lines = [f"🎬 #{job['id']} · {job['name']}  (chế độ sub)",
             "🔗 Link:" + ("\n" + "\n".join(f"  • {l}" for l in links.splitlines()) if links
                          else " CHƯA CÓ – reply tin này bằng link Shopee (tối đa 3, mỗi link 1 dòng)"),
             f"📝 Caption: {plan.get('post_caption', '')}",
             "", "🇻🇳 Sub:"]
    for i, c in enumerate(plan["cues"]):
        if c.get("vi"):
            lines.append(f"{i}. [{c['start']:.0f}s] {c['vi']}")
    lines += ["", "Câu nào dịch chưa ổn thì reply tin này, ví dụ: 'câu 3 dịch là ...' hoặc 'dịch tự nhiên hơn'."]
    return "\n".join(lines)


ASK = ("✏️ Video #{id}: sub dịch chỗ nào chưa ổn?\n"
       "Gõ góp ý vào đây là được, không cần reply. Ví dụ:\n"
       "• câu 3 dịch là: trộn đều rồi để nghỉ 10 phút\n"
       "• dịch tự nhiên hơn, xưng mình – mọi người\n"
       "• bỏ câu 5\n\n"
       "Gõ \"tự do\" để bot dịch lại kiểu khác · gõ /huy để hủy.")
