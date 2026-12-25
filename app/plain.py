"""'goc' mode: keep the original sound and content, only make the picture slightly different from the source
(random light zoom, colour, warmth, optional flip; 1080x1920/30fps; optional speed-up). No AI, no voice."""
import json
import os

from . import render


def render_video(src, plan, workdir, out_path, seed=0):
    base = os.path.join(workdir, "base.mp4")
    render._base(src, plan, base, seed)            # same light variation the other modes use (no text bands)
    render._run(["ffmpeg", "-y", "-loglevel", "error", "-i", base, "-i", src, "-map", "0:v", "-map", "1:a:0?",
                 "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out_path])
    try:
        os.remove(base)
    except OSError:
        pass


def buttons(job_id):
    return json.dumps({"inline_keyboard": [
        [{"text": "✅ Duyệt & đăng", "callback_data": f"ok:{job_id}"}],
        [{"text": "🗑 Bỏ", "callback_data": f"no:{job_id}"}],
    ]})


def caption(job, plan):
    links = job["product_link"]
    speed = float(plan.get("speed") or 1.0)
    return "\n".join([
        f"🎬 #{job['id']} · {job['name']}  (chế độ gốc – chỉ chỉnh nhẹ hình)",
        "🔗 Link:" + ("\n" + "\n".join(f"  • {l}" for l in links.splitlines()) if links
                     else " CHƯA CÓ – reply tin này bằng link Shopee (tối đa 3, mỗi link 1 dòng)"),
        "📝 Caption: " + (plan.get("post_caption") or "chưa có – reply tin này bằng caption muốn đăng"),
        f"⏩ Tốc độ: x{speed:g}" if abs(speed - 1) > 0.01 else "⏩ Tốc độ: giữ nguyên",
    ])
