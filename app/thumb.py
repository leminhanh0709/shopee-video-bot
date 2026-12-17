"""Thumbnail: Claude looks at ~10 frames + what the video says, picks the best frame and writes a short
hook (3-6 words). The frame gets the same foreign-text blur as the video, the hook is printed big on top."""
import base64
import io
import os
import re
import subprocess

import anthropic
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from . import claude_script, config

W, H = 1080, 1920
N_FRAMES = 10

PROMPT = """Bạn chọn ảnh bìa (thumbnail) cho một video ngắn đăng Facebook Reels ở Việt Nam.
Bên trên là {n} khung hình lấy từ video, đánh số 0..{last} theo thứ tự thời gian.
Nội dung video: {context}

Nhiệm vụ:
1. Xếp hạng các khung hình từ hợp làm ảnh bìa nhất đến kém nhất: rõ nét, thấy rõ chủ thể/sản phẩm/nhân vật,
   biểu cảm hoặc khoảnh khắc gây tò mò, không mờ, không đang chuyển cảnh.
2. Viết dòng chữ in trên ảnh bìa: 3-6 từ tiếng Việt, VIẾT HOA, gây tò mò, đúng nội dung video, không giật tít sai sự thật,
   không emoji, không dấu ngoặc kép.

Trả lời đúng 2 dòng, không giải thích:
THU_TU: các số khung hình cách nhau dấu phẩy, tốt nhất trước
CHU: dòng chữ ảnh bìa"""


def _frame(src, t, plan):
    """Frame at t seconds with the foreign text blurred like in the video, fitted to 1080x1920."""
    seek = t * float(plan.get("speed") or 1.0)   # t is on the (maybe sped-up) video's timeline; src is the original
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", f"{seek:.2f}", "-i", src, "-frames:v", "1",
                        "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    im = Image.open(io.BytesIO(p.stdout)).convert("RGB")
    w, h = im.size
    for b in plan.get("text_bands") or []:
        live = b.get("always") or not b.get("windows") or any(a <= t <= z for a, z in b["windows"])
        if not live:
            continue
        box = (int(b.get("x_left", 0) * w), int(b["y_top"] * h), int(b.get("x_right", 1) * w), int(b["y_bottom"] * h))
        if box[2] - box[0] > 4 and box[3] - box[1] > 4:
            im.paste(im.crop(box).filter(ImageFilter.GaussianBlur(max(6, (box[3] - box[1]) // 3))), box[:2])
    if h / w >= H / W - 0.02:                      # tall: cover + centre crop
        s = max(W / w, H / h)
        im = im.resize((int(w * s) + 1, int(h * s) + 1))
        x, y = (im.width - W) // 2, (im.height - H) // 2
        return im.crop((x, y, x + W, y + H))
    bg = im.resize((int(w * H / h) + 1, H)).crop((0, 0, W, H)).filter(ImageFilter.GaussianBlur(30))
    fg = im.resize((W, int(h * W / w)))
    bg.paste(fg, (0, (H - fg.height) // 2))
    return bg


def _font(size):
    return ImageFont.truetype(os.path.join(config.FONT_DIR, "BeVietnamPro-Black.ttf"), size)


def _wrap(draw, text, font, maxw):
    lines, cur = [], ""
    for word in text.split():
        test = (cur + " " + word).strip()
        if draw.textlength(test, font=font) <= maxw or not cur:
            cur = test
        else:
            lines.append(cur); cur = word
    return lines + ([cur] if cur else [])


def draw(frame, text, out_path):
    im = frame.copy()
    d = ImageDraw.Draw(im)
    text = re.sub(r"\s+", " ", text.strip().upper())
    size = 128
    while True:
        font = _font(size)
        lines = _wrap(d, text, font, W - 140)
        if len(lines) <= 3 or size <= 70:
            break
        size -= 8
    lh = int(size * 1.22)
    top = int(H * 0.16)
    box_h = lh * len(lines) + 70
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle((40, top - 35, W - 40, top - 35 + box_h), 36, fill=(0, 0, 0, 150))
    im = Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")
    d = ImageDraw.Draw(im)
    for i, line in enumerate(lines):
        x = (W - d.textlength(line, font=font)) / 2
        d.text((x, top + i * lh), line, font=font, fill=(255, 214, 0), stroke_width=7, stroke_fill=(0, 0, 0))
    im.save(out_path, "JPEG", quality=90)
    return out_path


def make(src, plan, workdir, context):
    """Picks frame + hook with Claude. Stores {"times", "order", "idx", "text"} in plan["thumb"]; returns jpg path."""
    end = plan.get("end_cut") or claude_script.probe_duration(src)
    times = [round(end * (0.06 + 0.88 * k / (N_FRAMES - 1)), 2) for k in range(N_FRAMES)]
    content = []
    for k, t in enumerate(times):
        im = _frame(src, t, plan)
        im.thumbnail((384, 683))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80)
        content += [{"type": "text", "text": f"Khung {k} (giây {t:.0f})"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": base64.b64encode(buf.getvalue()).decode()}}]
    content.append({"type": "text", "text": PROMPT.format(n=len(times), last=len(times) - 1,
                                                          context=(context or "(không có lời, chỉ có hình)")[:3000])})
    msg = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY).messages.create(
        model=config.CLAUDE_MODEL, max_tokens=300, messages=[{"role": "user", "content": content}])
    reply = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    order, text = [], ""
    for line in reply.splitlines():
        if line.upper().startswith("THU_TU"):
            order = [int(x) for x in re.findall(r"\d+", line.split(":", 1)[-1]) if int(x) < len(times)]
        elif line.upper().startswith("CHU"):
            text = line.split(":", 1)[-1].strip().strip('"')
    order = list(dict.fromkeys(order + list(range(len(times)))))
    plan["thumb"] = {"times": times, "order": order, "idx": 0, "text": text or "XEM ĐẾN CUỐI NHÉ"}
    return redraw(src, plan, workdir)


def redraw(src, plan, workdir):
    """Re-make thumb.jpg from plan["thumb"] (after 'Đổi ảnh' or a new text) without asking Claude again."""
    th = plan["thumb"]
    t = th["times"][th["order"][th["idx"] % len(th["order"])]]
    return draw(_frame(src, t, plan), th["text"], os.path.join(workdir, "thumb.jpg"))
