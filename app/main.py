"""Entry point: Drive watcher + job worker + Telegram approval listener."""
import json
import os
import re
import shutil
import threading
import time
import traceback

from . import claude_script, config, db, drive, dub, facebook, listen, music, plain, render, textdetect, thumb, vietsub, telegram_bot as tg

URL_RE = re.compile(r"https?://\S+")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def job_dir(job_id):
    d = os.path.join(config.WORK_DIR, f"job{job_id}")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------- disk cleanup (Railway volume is small) ----------------
TEMP = ("ocr", "ocr_sub", "frames", "base.mp4", "cut.mp4", "preview.mp4", "mix.f32")
FAILED_KEEP = 2 * 86400          # failed jobs keep their source 2 days so "Thử lại" doesn't re-download


def scratch(job_id):
    """Where the big temporary files go (intermediate video, OCR frames...): the container's own disk,
    not the small paid volume - as long as it has room; otherwise the job folder on the volume as before."""
    d = os.path.join(config.SCRATCH_DIR, f"job{job_id}")
    try:
        os.makedirs(d, exist_ok=True)
        if shutil.disk_usage(d).free >= 3 * 1024 ** 3:
            return d
    except OSError:
        pass
    return job_dir(job_id)


def disk_report():
    """/dung: what is using the volume."""
    def size(path):
        if os.path.isfile(path):
            return os.path.getsize(path)
        return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs) if os.path.isdir(path) else 0
    mb = lambda b: f"{b / 1e6:,.0f} MB"
    u = shutil.disk_usage(config.DATA_DIR)
    lines = [f"💾 Ổ bot (volume): đã dùng {mb(u.used)} / {mb(u.total)} · còn trống {mb(u.free)}",
             f"• Kho nhạc đã tải về (cache): {mb(size(os.path.join(config.DATA_DIR, 'music_cache')))}",
             f"• Dữ liệu bot: {mb(size(config.DB_PATH))}"]
    jobs = []
    for name in os.listdir(config.WORK_DIR):
        m = re.fullmatch(r"job(\d+)", name)
        if m:
            j = db.get(int(m.group(1)))
            jobs.append((size(os.path.join(config.WORK_DIR, name)), int(m.group(1)), j["status"] if j else "không rõ"))
    lines.append(f"• Thư mục video: {len(jobs)} cái, tổng {mb(sum(j[0] for j in jobs))}")
    for b, jid, st in sorted(jobs, reverse=True)[:10]:
        lines.append(f"   #{jid}: {mb(b)} ({STATUS_VI.get(st, st)})")
    try:
        t = shutil.disk_usage(config.SCRATCH_DIR if os.path.isdir(config.SCRATCH_DIR) else "/tmp")
        lines.append(f"🗂 Đĩa tạm của máy (cho file trung gian): còn trống {mb(t.free)}")
    except OSError:
        pass
    lines.append("\nGõ /don để xóa kho nhạc tạm + video lỗi + video không còn cần.")
    return "\n".join(lines)


def deep_clean():
    """/don: music cache (re-downloaded when needed), failed jobs, then the normal cleanup."""
    shutil.rmtree(os.path.join(config.DATA_DIR, "music_cache"), ignore_errors=True)
    for name in os.listdir(config.WORK_DIR):
        m = re.fullmatch(r"job(\d+)", name)
        if m:
            j = db.get(int(m.group(1)))
            if j and j["status"] == "failed":
                shutil.rmtree(os.path.join(config.WORK_DIR, name), ignore_errors=True)
    cleanup()


def fast_src(job, src, speed):
    """Source video sped up (picture AND original sound, pitch kept) - sub/long/nhac modes, VIDEO_SPEED.
    Hearing, reading, translating and dubbing then all run on this faster timeline, so they stay in sync."""
    if abs(speed - 1.0) < 0.01:
        return src
    out = os.path.join(scratch(job["id"]), f"src_x{speed:.2f}.mp4")
    if os.path.exists(out):
        return out
    step(job, f"tăng tốc video x{speed:g}")
    vf = f"[0:v]setpts=PTS/{speed:.4f}[v]"
    args = ["ffmpeg", "-y", "-loglevel", "error", "-i", src]
    if vietsub._has_audio(src):
        args += ["-filter_complex", vf + f";[0:a]atempo={speed:.4f}[a]", "-map", "[v]", "-map", "[a]",
                 "-c:a", "aac", "-b:a", "192k"]
    else:
        args += ["-filter_complex", vf, "-map", "[v]"]
    render._run(args + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16", out + ".part.mp4"])
    os.replace(out + ".part.mp4", out)
    return out


def tidy(d):
    """Delete working files once a video is made; keep src.mp4 (for rewrite/swap) and final.mp4 (to post)."""
    for name in TEMP:
        p = os.path.join(d, name)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def fetch_src(job, src):
    """Download the source video, unless a COMPLETE copy is already there. Downloads go to a .part file
    first, so a download cut off (disk full, restart) can never leave a broken src.mp4 behind."""
    if os.path.exists(src):
        try:
            claude_script.probe_duration(src)
            return
        except Exception:
            log(job["id"], "src.mp4 broken, downloading again")
            os.remove(src)
    step(job, "tải video từ Drive")
    part = src + ".part"
    drive.download(job["drive_file_id"], part)
    os.replace(part, src)


THUMB_HELP = "Bấm 🖼 Đổi ảnh để lấy khung hình khác · reply ảnh này bằng  thumb: chữ mới  để đổi chữ."


def thumb_context(plan):
    if plan.get("segments"):                                       # voice mode script
        return " ".join([plan.get("headline", "")] + [s["voice"] for s in plan["segments"]])
    if plan.get("cues"):                                           # sub / long
        return (plan.get("summary", "") + " | " + " / ".join(c["vi"] for c in plan["cues"] if c.get("vi")))
    return plan.get("post_caption", "")                            # music: only the owner's caption, if any


def send_thumb(job, plan, src, d, fresh=False):
    """Make (or re-draw) the cover image and send it to Telegram. Never fails the video."""
    if not config.THUMB_ENABLED:
        return
    try:
        if fresh or not plan.get("thumb"):
            step(job, "làm thumbnail")
            path = thumb.make(src, plan, d, thumb_context(plan))
        else:
            path = thumb.redraw(src, plan, d)
        res = tg.send_photo(path, f"🖼 Thumbnail #{job['id']}: {plan['thumb']['text']}\n{THUMB_HELP}",
                            json.dumps({"inline_keyboard": [[{"text": "🖼 Đổi ảnh", "callback_data": f"th:{job['id']}"}]]}))
        plan["thumb"]["msg"] = res["message_id"]
    except Exception as e:
        traceback.print_exc()
        log(job["id"], "thumbnail failed (ignored):", e)


def job_by_thumb_msg(msg_id):
    for j in db.with_status("waiting_approval"):
        try:
            if json.loads(j["script_json"] or "{}").get("thumb", {}).get("msg") == msg_id:
                return j
        except Exception:
            pass
    return None


def send_preview(job, out, d, link):
    """Send the finished video to Telegram. Uploads from Railway sometimes stall: retry, and if it still
    fails don't throw the finished video away - send the Drive link instead (the video is already there)."""
    preview = render.telegram_preview(out, scratch(job["id"]))
    cap = f"🎬 #{job['id']} · {job['name']}"
    last = None
    for attempt in range(3):
        try:
            return tg.send_video(preview, cap, None)
        except Exception as e:
            last = e
            log(job["id"], f"send video to Telegram failed (try {attempt + 1}):", e)
            time.sleep(15)
    tg.send_text(f"{cap}\n⚠️ Gửi video qua Telegram bị lỗi mạng ({str(last)[:120]}).\n"
                 f"Video đã làm xong, xem trên Drive: {link or 'thư mục Thành phẩm'}")


def cleanup():
    """Remove whole job folders that are no longer needed (posted/approved/rejected, old failures)."""
    freed = 0
    for name in os.listdir(config.WORK_DIR):
        m = re.fullmatch(r"job(\d+)", name)
        d = os.path.join(config.WORK_DIR, name)
        if not m or not os.path.isdir(d):
            continue
        try:
            job = db.get(int(m.group(1)))
            done = not job or job["status"] in ("approved", "posted", "rejected")
            old_fail = job and job["status"] == "failed" and time.time() - (job["updated_at"] or 0) > FAILED_KEEP
            size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(d) for f in fs)
            if done or old_fail:
                shutil.rmtree(d, ignore_errors=True)
            else:
                tidy(d)
            freed += size - (sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(d) for f in fs)
                             if os.path.isdir(d) else 0)
        except Exception as e:
            log("cleanup", name, "failed:", e)
    if freed:
        log(f"cleanup freed {freed / 1e6:.0f} MB")


# ---------------- Drive watcher ----------------
def scan_drive():
    for f in drive.list_inbox():
        if db.exists(f["id"]):
            continue
        link = drive.product_link_from(f["name"], f.get("description", ""))
        mode = music.mode_from_name(f["name"])
        jid = db.create(f["id"], f["name"], link, mode)
        if jid:
            log("new job", jid, mode, f["name"], link)


# ---------------- Worker ----------------
def caption_for(job, plan):
    lines = [f"🎬 #{job['id']} · {job['name']}",
             "🔗 Link:" + ("\n" + "\n".join(f"  • {l}" for l in job["product_link"].splitlines())
                          if job["product_link"] else " CHƯA CÓ – reply tin này bằng link Shopee (tối đa 3, mỗi link 1 dòng)"),
             f"🪝 Hook: {plan.get('headline', '')}",
             "", "📝 Thoại:"]
    for s in plan["segments"]:
        lines.append(f"• {s['voice']}")
    lines.append(f"• {plan.get('cta_voice', '')}")
    lines += ["", "Reply tin này bằng góp ý (vd: 'hài hơn, ngắn lại') để bot viết lại theo ý mày."]
    return "\n".join(lines)


CURRENT = {"job": None, "name": "", "step": "", "since": 0}


def step(job, text):
    CURRENT.update(job=job["id"], name=job["name"], step=text, since=time.time())
    log(job["id"], text)


def process_music(job):
    jid = job["id"]
    db.update(jid, status="processing", attempts=(job["attempts"] or 0) + 1)
    d = job_dir(jid)
    src = os.path.join(d, "src.mp4")
    if not os.path.exists(src):
        tg.send_text(f"⏳ Bắt đầu làm video #{jid} ({job['name']}) – chế độ nhạc. Khoảng 3–5 phút.")
    fetch_src(job, src)
    if not config.DRIVE_MUSIC_FOLDER_ID:
        raise RuntimeError("Chưa có DRIVE_MUSIC_FOLDER_ID (thư mục kho nhạc) trong Variables trên Railway")
    library = music.library()
    if not library:
        raise RuntimeError("Thư mục kho nhạc trên Drive chưa có bài nhạc nào")
    style = music.style_from_name(job["name"])
    tracks = music.for_style(library, style)
    if not tracks:
        have = ", ".join(music.folders(library)) or "chưa có thư mục con nào"
        raise RuntimeError(f"Không thấy thư mục nhạc '{style}' (hoặc thư mục đó chưa có bài nào) trong kho nhạc. "
                           f"Các thư mục đang có: {have}. Tạo thư mục rồi bấm Thử lại.")
    previous = json.loads(job["script_json"]) if job.get("script_json") else None
    spd = float((previous or {}).get("speed", config.VIDEO_SPEED))
    vsrc = fast_src(job, src, spd)
    if previous:                                    # "Đổi nhạc": reuse text detection, new random track
        step(job, "đổi bài nhạc khác")
        used = previous.get("music_history", []) + [previous["track_id"]]
        plan = dict(previous, music_history=used, **music.pick(tracks, used))
    else:
        dur = claude_script.probe_duration(vsrc)
        plan = {"mode": "music", "end_cut": dur, "text_bands": [], "flip_safe": False, "music_history": [],
                "style": style, "speed": spd, **music.pick(tracks)}
        step(job, "tìm chữ nước ngoài để che")
        try:
            bands, title_t = textdetect.detect(vsrc, scratch(jid), dur)
            if title_t and title_t < dur:
                plan["end_cut"] = title_t           # cut the ending title/recipe card
            plan["text_bands"] = bands
        except Exception as e:
            log(jid, "OCR failed:", e)
    step(job, "ghép nhạc và dựng video")
    out = os.path.join(d, "final.mp4")
    music.render_video(vsrc, plan, scratch(jid), out, music.track_file({"id": plan["track_id"], "name": plan["track_name"]}),
                       seed=jid * 100 + (job["attempts"] or 0))
    name = re.sub(r"\.[A-Za-z0-9]+$", "", job["name"]) + f"__nhac_v{(job['attempts'] or 0) + 1}.mp4"
    out_id, out_link = drive.upload(out, name, config.DRIVE_OUTPUT_FOLDER_ID, description=job["product_link"] or "")
    try:
        drive.move(job["drive_file_id"], config.DRIVE_SOURCE_DONE_FOLDER_ID)
    except Exception as e:
        log(jid, "move source failed (ignored):", e)
    send_preview(job, out, d, out_link)
    msg = tg.send_text(music.caption(job, plan), markup=music.buttons(jid))
    send_thumb(job, plan, src, d)
    db.update(jid, status="waiting_approval", script=plan, output_path=out, output_drive_id=out_id,
              tg_message_id=msg["message_id"] if msg else None, rewrite_note=None, error=None)
    CURRENT.update(job=None, step="")
    log(jid, "sent for approval (music)")


def process_plain(job):
    """'goc' mode: original sound kept, picture lightly varied, no text hiding, no AI except the thumbnail."""
    jid = job["id"]
    db.update(jid, status="processing", attempts=(job["attempts"] or 0) + 1)
    d = job_dir(jid)
    src = os.path.join(d, "src.mp4")
    tg.send_text(f"⏳ Bắt đầu làm video #{jid} ({job['name']}) – chế độ gốc (chỉ chỉnh nhẹ hình). Khoảng 3–6 phút.")
    fetch_src(job, src)
    previous = json.loads(job["script_json"]) if job.get("script_json") else None
    spd = float((previous or {}).get("speed", config.VIDEO_SPEED))
    vsrc = fast_src(job, src, spd)
    plan = {"mode": "plain", "end_cut": claude_script.probe_duration(vsrc), "text_bands": [],
            "flip_safe": True, "speed": spd}              # flip still only when FLIP_ENABLED=1
    if previous:
        plan["post_caption"] = previous.get("post_caption", "")
    step(job, "chỉnh nhẹ hình")
    out = os.path.join(d, "final.mp4")
    plain.render_video(vsrc, plan, scratch(jid), out, seed=jid * 100 + (job["attempts"] or 0))
    name = re.sub(r"\.[A-Za-z0-9]+$", "", job["name"]) + f"__goc_v{(job['attempts'] or 0) + 1}.mp4"
    out_id, out_link = drive.upload(out, name, config.DRIVE_OUTPUT_FOLDER_ID, description=job["product_link"] or "")
    try:
        drive.move(job["drive_file_id"], config.DRIVE_SOURCE_DONE_FOLDER_ID)
    except Exception as e:
        log(jid, "move source failed (ignored):", e)
    send_preview(job, out, d, out_link)
    msg = tg.send_text(plain.caption(job, plan), markup=plain.buttons(jid))
    send_thumb(job, plan, src, d)
    db.update(jid, status="waiting_approval", script=plan, output_path=out, output_drive_id=out_id,
              tg_message_id=msg["message_id"] if msg else None, rewrite_note=None, error=None)
    CURRENT.update(job=None, step="")
    log(jid, "sent for approval (plain)")


RENDER = "__render__"            # rewrite_note value: the owner approved the translation -> make the video


def text_buttons(job_id):
    return json.dumps({"inline_keyboard": [
        [{"text": "✅ Làm video", "callback_data": f"mk:{job_id}"}],
        [{"text": "✏️ Sửa lời", "callback_data": f"re:{job_id}"},
         {"text": "🗑 Bỏ", "callback_data": f"no:{job_id}"}],
    ]})


def send_long(text, markup):
    """Telegram messages max out at 4096 characters: long line lists go out in parts, buttons on the last."""
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800 and cur:
            parts.append(cur); cur = ""
        cur += line + "\n"
    parts.append(cur)
    msg = None
    for i, part in enumerate(parts):
        msg = tg.send_text(part, markup=markup if i == len(parts) - 1 else None)
    return msg


def get_cues(job, src, d, plan):
    """What is said, with timing: Groq listening if there's a key and people talk, else OCR of the subtitles."""
    bands = plan.get("text_bands") or []
    sub_line = next((b for b in bands if b["y_bottom"] - b["y_top"] <= 0.09 and b["y_top"] > 0.3), None)
    if listen.enabled():
        step(job, "nghe lời thoại (Groq)")
        try:
            y_mid = (sub_line["y_top"] + sub_line["y_bottom"]) / 2 if sub_line else 0.72
            cues = listen.transcribe(src, d, plan["end_cut"], y_mid=y_mid)
            if listen.worth_it(cues):
                return cues, "listen"
            log(job["id"], "almost no speech, reading on-screen subtitles instead")
        except Exception as e:
            log(job["id"], "Groq failed, reading on-screen subtitles instead:", e)
    step(job, "đọc sub tiếng Trung trên hình (lâu)")
    cues = [c for c in textdetect.read_subs(src, d, plan["end_cut"]) if c["start"] < plan["end_cut"] - 0.2]
    return cues, "ocr"


def process_sub(job, kind="sub"):
    """kind 'sub': Vietnamese subtitles over the Chinese ones. kind 'dub': same + Vbee reads every line.
    With TEXT_REVIEW on, the translation goes to Telegram first; the video is made after '✅ Làm video'."""
    mod, label = (dub, "lồng tiếng") if kind == "dub" else (vietsub, "sub")
    jid = job["id"]
    db.update(jid, status="processing", attempts=(job["attempts"] or 0) + 1)
    d = job_dir(jid)
    src = os.path.join(d, "src.mp4")
    previous = json.loads(job["script_json"]) if job.get("script_json") else None
    note = job.get("rewrite_note")
    if not previous:
        tg.send_text(f"⏳ Bắt đầu làm video #{jid} ({job['name']}) – chế độ {label}. "
                     + ("Video dài 2–3 phút có thể mất 20–40 phút, cứ để bot chạy." if not listen.enabled()
                        else "Khoảng 5–10 phút có lời dịch để mày duyệt." if config.TEXT_REVIEW
                        else "Khoảng 10–25 phút có video."))
    fetch_src(job, src)
    spd = float((previous or {}).get("speed", config.VIDEO_SPEED))
    if previous and note == RENDER:                 # translation approved -> straight to making the video
        plan = previous
    elif previous:                                  # "Sửa lời": keep what was heard/read, only translate again
        plan = previous
        old = [dict(c) for c in plan["cues"]]
        step(job, f"Claude dịch lại ({label})")
        plan["cues"], plan["post_caption"], plan["summary"] = mod.translate(
            plan["cues"], rewrite_note=note, previous=old, heard=plan.get("source") == "listen")
    else:
        vsrc = fast_src(job, src, spd)               # everything below works on the sped-up video
        dur = claude_script.probe_duration(vsrc)
        plan = {"mode": kind, "end_cut": dur, "text_bands": [], "flip_safe": False, "speed": spd}
        step(job, "tìm chữ nước ngoài để che")
        try:
            bands, _ = textdetect.detect(vsrc, scratch(jid), dur)   # sub mode keeps the whole video: no "title card" cut
            plan["text_bands"] = bands                  # (a fixed notice + 2-line caption looked like a card)
        except Exception as e:
            log(jid, "OCR failed:", e)
        cues, plan["source"] = get_cues(job, vsrc, scratch(jid), plan)
        if not cues:
            raise RuntimeError("Không nghe/đọc được lời tiếng Trung nào trong video – thử đổi tên file sang "
                               "chế độ voice hoặc nhac.")
        step(job, f"Claude dịch ({label})")
        plan["cues"], plan["post_caption"], plan["summary"] = mod.translate(cues, heard=plan["source"] == "listen")
    if config.TEXT_REVIEW and note != RENDER:      # show the words first, make the video only when approved
        msg = send_long("📝 BẢN DỊCH – CHƯA LÀM VIDEO\n"
                        "👉 Ưng thì bấm ✅ Làm video. Chưa ổn thì bấm ✏️ Sửa lời hoặc reply tin có nút bấm.\n\n"
                        + mod.caption(job, plan), text_buttons(jid))
        db.update(jid, status="waiting_text", script=plan, tg_message_id=msg["message_id"] if msg else None,
                  output_path=None, rewrite_note=None, error=None)     # an older video (if any) is now stale
        CURRENT.update(job=None, step="")
        log(jid, f"translation sent for review ({kind})")
        return
    step(job, "lồng tiếng, gắn sub và dựng video" if kind == "dub" else "gắn sub và dựng video")
    out = os.path.join(d, "final.mp4")
    mod.render_video(fast_src(job, src, spd), plan, scratch(jid), out, seed=jid * 100 + (job["attempts"] or 0))
    suffix = "long" if kind == "dub" else "sub"
    name = re.sub(r"\.[A-Za-z0-9]+$", "", job["name"]) + f"__{suffix}_v{(job['attempts'] or 0) + 1}.mp4"
    out_id, out_link = drive.upload(out, name, config.DRIVE_OUTPUT_FOLDER_ID, description=job["product_link"] or "")
    try:
        drive.move(job["drive_file_id"], config.DRIVE_SOURCE_DONE_FOLDER_ID)
    except Exception as e:
        log(jid, "move source failed (ignored):", e)
    send_preview(job, out, d, out_link)
    msg = send_long(mod.caption(job, plan), mod.buttons(jid))
    send_thumb(job, plan, src, d)
    db.update(jid, status="waiting_approval", script=plan, output_path=out, output_drive_id=out_id,
              tg_message_id=msg["message_id"] if msg else None, rewrite_note=None, error=None)
    CURRENT.update(job=None, step="")
    log(jid, f"sent for approval ({kind})")


def process(job):
    try:
        if job.get("mode") == "music":
            return process_music(job)
        if job.get("mode") == "sub":
            return process_sub(job)
        if job.get("mode") == "dub":
            return process_sub(job, kind="dub")
        if job.get("mode") == "plain":
            return process_plain(job)
        return process_voice(job)
    finally:
        tidy(job_dir(job["id"]))                    # success or failure: drop the big temporary files
        shutil.rmtree(os.path.join(config.SCRATCH_DIR, f"job{job['id']}"), ignore_errors=True)


def process_voice(job):
    jid = job["id"]
    db.update(jid, status="processing", attempts=(job["attempts"] or 0) + 1)
    tg.send_text(f"⏳ Bắt đầu làm video #{jid} ({job['name']}). Khoảng 5–10 phút.")
    d = job_dir(jid)
    src = os.path.join(d, "src.mp4")
    fetch_src(job, src)
    previous = json.loads(job["script_json"]) if job.get("script_json") else None
    step(job, "Claude viết thoại")
    plan = claude_script.write_script(src, scratch(jid), rewrite_note=job.get("rewrite_note"), previous=previous)
    step(job, "tìm chữ nước ngoài để che")
    try:
        bands, title_t = textdetect.detect(src, scratch(jid), plan["end_cut"])
        if title_t and title_t < plan["end_cut"] and any(s["start"] < title_t - 0.3 for s in plan["segments"]):
            plan["end_cut"] = title_t
            plan["segments"] = [s for s in plan["segments"] if s["start"] < title_t - 0.3]
            plan["segments"][-1]["end"] = title_t
        plan["text_bands"] = bands
    except Exception as e:
        log(jid, "OCR failed, using Claude's estimate:", e)
    out = os.path.join(d, "final.mp4")
    step(job, "lồng tiếng và dựng video")
    render.render(src, plan, scratch(jid), out, seed=jid * 100 + (job["attempts"] or 0))
    name = re.sub(r"\.[A-Za-z0-9]+$", "", job["name"]) + f"__vi_v{(job['attempts'] or 0) + 1}.mp4"
    out_id, out_link = drive.upload(out, name, config.DRIVE_OUTPUT_FOLDER_ID, description=job["product_link"] or "")
    try:
        drive.move(job["drive_file_id"], config.DRIVE_SOURCE_DONE_FOLDER_ID)
    except Exception as e:
        log(jid, "move source failed (ignored):", e)
    send_preview(job, out, d, out_link)
    msg = tg.send_text(caption_for(job, plan), markup=tg.buttons(jid))
    send_thumb(job, plan, src, d)
    msg_id = msg["message_id"] if msg else None
    db.update(jid, status="waiting_approval", script=plan, output_path=out, output_drive_id=out_id,
              tg_message_id=msg_id, rewrite_note=None, error=None)
    CURRENT.update(job=None, step="")
    log(jid, "sent for approval")


def worker():
    last_scan = 0
    last_clean = time.time()
    while True:
        try:
            if time.time() - last_clean > 3600:
                last_clean = time.time()
                cleanup()
            if time.time() - last_scan > config.DRIVE_POLL_SECONDS:
                last_scan = time.time()
                scan_drive()
            job = db.next_queued()
            if not job:
                time.sleep(5)
                continue
            try:
                process(job)
            except Exception as e:
                traceback.print_exc()
                CURRENT.update(job=None, step="")
                db.update(job["id"], status="failed", error=str(e)[:1000])
                tg.send_text(f"❌ Video #{job['id']} ({job['name']}) bị lỗi:\n{str(e)[:800]}",
                             markup=json.dumps({"inline_keyboard": [[{"text": "🔁 Thử lại",
                                                                       "callback_data": f"retry:{job['id']}"}]]}))
        except Exception:
            traceback.print_exc()
            time.sleep(30)


# ---------------- Telegram listener ----------------
def approve(job):
    jid = job["id"]
    tg.clear_buttons(job["tg_message_id"])
    if not config.FB_ENABLED:
        db.update(jid, status="approved")
        tg.send_text("✅ Đã duyệt. Video thành phẩm đã nằm trong thư mục Drive. (Chưa bật đăng Facebook – FB_ENABLED=0)",
                     reply_to=job["tg_message_id"])
        return
    if not job["product_link"]:
        tg.send_text("⚠️ Chưa có link sản phẩm. Reply tin video bằng link Shopee rồi bấm Duyệt lại.",
                     reply_to=job["tg_message_id"])
        return
    tg.send_text("⏳ Đang đăng lên fanpage...", reply_to=job["tg_message_id"])
    plan = json.loads(job["script_json"])
    th = os.path.join(job_dir(jid), "thumb.jpg") if plan.get("thumb") else None
    vid, _, url = facebook.publish(job["output_path"], plan.get("post_caption", ""), job["product_link"], th)
    db.update(jid, status="posted", fb_post_id=vid)
    tg.send_text(f"🎉 Đã đăng và comment link: {url}", reply_to=job["tg_message_id"])
    shutil.rmtree(job_dir(jid), ignore_errors=True)


def status_text():
    lines = ["✅ Bot đang chạy."]
    if CURRENT["job"]:
        mins = int((time.time() - CURRENT["since"]) // 60)
        lines.append(f"⚙️ Đang làm #{CURRENT['job']} ({CURRENT['name']}): {CURRENT['step']} ({mins} phút)")
    else:
        lines.append("💤 Không có video nào đang làm.")
    c = db.counts()
    if c.get("awaiting_note"):
        lines.append(f"✍️ Đang chờ mày gõ hướng viết lại: {c['awaiting_note']} video")
    if c.get("waiting_text"):
        lines.append(f"📝 Đang chờ mày duyệt lời dịch: {c['waiting_text']} video")
    lines.append(f"📥 Đang chờ làm: {c.get('queued', 0)} · 👀 Chờ duyệt: {c.get('waiting_approval', 0)} · "
                 f"❌ Lỗi: {c.get('failed', 0)} · 🎉 Đã đăng: {c.get('posted', 0)}")
    return "\n".join(lines)


REWRITE_ASK = ("✍️ Video #{id}: mày muốn viết lại thoại theo hướng nào?\n"
               "Gõ yêu cầu vào đây là được, không cần reply. Ví dụ:\n"
               "• hài hơn, câu ngắn, hook mạnh hơn\n"
               "• kể chuyện kiểu drama mẹ chồng nàng dâu\n"
               "• nhấn vào tiện lợi, tiết kiệm thời gian\n\n"
               "Gõ \"tự do\" để bot tự chọn góc mới · gõ /huy để hủy.")


def set_buttons(job):
    try:
        tg.call("editMessageReplyMarkup", {"chat_id": config.TELEGRAM_ADMIN_CHAT_ID,
                                           "message_id": job["tg_message_id"], "reply_markup": _buttons(job)})
    except Exception:
        tg.send_text(f"Video #{job['id']}:", markup=_buttons(job))


def _buttons(job):
    if job.get("status") == "waiting_text" or (job.get("mode") in ("sub", "dub") and not job.get("output_path")):
        return text_buttons(job["id"])
    if job.get("mode") == "dub":
        return dub.buttons(job["id"])
    if job.get("mode") == "plain":
        return plain.buttons(job["id"])
    return vietsub.buttons(job["id"]) if job.get("mode") == "sub" else tg.buttons(job["id"])


def cancel_rewrite(job, quiet=False):
    back = "waiting_text" if job.get("mode") in ("sub", "dub") and not job.get("output_path") else "waiting_approval"
    job = dict(job, status=back)
    db.update(job["id"], status=back)
    set_buttons(job)
    if not quiet:
        tg.send_text(f"↩️ Đã hủy viết lại video #{job['id']}. Video quay lại chờ duyệt.", reply_to=job["tg_message_id"])


def start_rewrite(job, note):
    free = note.strip().lower() in ("tự do", "tu do", "tự chọn", "random")
    db.update(job["id"], status="queued", rewrite_note=None if free else note.strip())
    msg = "góc mới do bot tự chọn" if free else note.strip()
    if job.get("mode") == "music":
        return tg.send_text(f"🎵 Video #{job['id']} là video nhạc nên bot đổi sang bài ngẫu nhiên khác, khoảng 2–3 phút.",
                            reply_to=job["tg_message_id"])
    if job.get("mode") in ("sub", "dub"):
        return tg.send_text(f"✏️ Ok, đang dịch lại video #{job['id']} theo ý: {msg}\nKhoảng 1–2 phút nữa có bản dịch mới.",
                            reply_to=job["tg_message_id"])
    tg.send_text(f"🔁 Ok, đang viết lại video #{job['id']} theo hướng: {msg}\nKhoảng 3–5 phút nữa có bản mới.",
                 reply_to=job["tg_message_id"])


STATUS_VI = {"waiting_text": "đang chờ mày duyệt lời dịch", "awaiting_note": "đang chờ mày gõ hướng viết lại", "queued": "đang chờ làm", "processing": "đang làm", "waiting_approval": "đang chờ mày duyệt",
             "approved": "đã duyệt", "posted": "đã đăng", "rejected": "đã bỏ", "failed": "bị lỗi"}


def handle_callback(cb):
    data = cb.get("data", "")
    if str(cb["from"]["id"]) != str(config.TELEGRAM_ADMIN_CHAT_ID):
        return tg.answer(cb["id"], "Không có quyền")
    action, _, jid = data.partition(":")
    job = db.get(int(jid)) if jid.isdigit() else None
    if not job:
        return tg.answer(cb["id"], "Không tìm thấy video")
    if action == "ok" and job["status"] == "waiting_approval":
        tg.answer(cb["id"], "Đang xử lý")
        try:
            approve(job)
        except Exception as e:
            traceback.print_exc()
            tg.send_text(f"❌ Đăng lỗi: {str(e)[:800]}", reply_to=job["tg_message_id"],
                         markup=music.buttons(job["id"]) if job.get("mode") == "music" else _buttons(job))
    elif action == "mk" and job["status"] == "waiting_text":
        tg.answer(cb["id"], "Đang làm video")
        tg.clear_buttons(job["tg_message_id"])
        db.update(job["id"], status="queued", rewrite_note=RENDER)
        tg.send_text(f"🎬 Ok, đang làm video #{job['id']} với lời dịch này. Khoảng 5–15 phút.",
                     reply_to=job["tg_message_id"])
    elif action == "re" and job["status"] in ("waiting_approval", "waiting_text"):
        tg.answer(cb["id"], "Mày muốn viết theo hướng nào?")
        old = db.latest_with_status("awaiting_note")       # only one rewrite question open at a time
        if old and old["id"] != job["id"]:
            cancel_rewrite(old, quiet=True)
        tg.clear_buttons(job["tg_message_id"])
        db.update(job["id"], status="awaiting_note")
        ask = {"sub": vietsub.ASK, "dub": dub.ASK}.get(job.get("mode"), REWRITE_ASK)
        tg.send_text(ask.format(id=job["id"]), reply_to=job["tg_message_id"])
    elif action == "mu" and job["status"] == "waiting_approval":
        tg.answer(cb["id"], "Đang đổi nhạc")
        tg.clear_buttons(job["tg_message_id"])
        db.update(job["id"], status="queued", rewrite_note=music.SWAP)
        tg.send_text(f"🎵 Đang đổi bài nhạc khác cho video #{job['id']}, khoảng 2–3 phút.", reply_to=job["tg_message_id"])
    elif action == "th" and job["status"] == "waiting_approval":
        tg.answer(cb["id"], "Đang đổi ảnh")
        plan = json.loads(job["script_json"])
        src = os.path.join(job_dir(job["id"]), "src.mp4")
        if plan.get("thumb") and os.path.exists(src):
            plan["thumb"]["idx"] += 1
            send_thumb(job, plan, src, job_dir(job["id"]))
            db.update(job["id"], script=plan)
    elif action == "no":
        tg.answer(cb["id"], "Đã bỏ")
        tg.clear_buttons(job["tg_message_id"])
        db.update(job["id"], status="rejected")
        shutil.rmtree(job_dir(job["id"]), ignore_errors=True)
    elif action == "retry" and job["status"] == "failed":
        tg.answer(cb["id"], "Thử lại")
        db.update(job["id"], status="queued")
    else:
        tg.answer(cb["id"], f"Video #{job['id']} {STATUS_VI.get(job['status'], job['status'])}, không cần bấm nữa")


def handle_message(msg):
    if str(msg.get("chat", {}).get("id")) != str(config.TELEGRAM_ADMIN_CHAT_ID):
        return
    text = (msg.get("text") or "").strip()
    if text in ("/start", "/help"):
        return tg.send_text("Bot đang chạy. Thả video vào thư mục Drive 'Chờ làm' (tên file kèm __mã link Shopee). "
                            "Reply tin video bằng link để gắn link, hoặc bằng góp ý để viết lại.")
    if text == "/status":
        return tg.send_text(status_text())
    if text == "/dung":
        return tg.send_text(disk_report())
    if text == "/don":
        if CURRENT["job"]:
            return tg.send_text("⏳ Bot đang làm video, chờ xong rồi gõ /don lại nhé.")
        deep_clean()
        return tg.send_text("🧹 Đã dọn xong.\n\n" + disk_report())
    rep = msg.get("reply_to_message")
    waiting = db.latest_with_status("awaiting_note")
    if text.lower() in ("/huy", "/hủy", "/cancel"):
        if waiting:
            cancel_rewrite(waiting)
        else:
            tg.send_text("Không có video nào đang chờ viết lại.")
        return
    # plain message (not a reply) while a rewrite question is open -> it's the rewrite direction
    if waiting and text and not rep and not text.startswith("/"):
        return start_rewrite(waiting, text)
    if not rep or not text:
        return
    job = db.by_message(rep["message_id"]) or job_by_thumb_msg(rep["message_id"])
    if not job:
        return
    m = re.match(r"^\s*thumb\s*[:：]\s*(.+)$", text, re.I | re.S)
    if m and job["status"] == "waiting_approval":
        plan = json.loads(job["script_json"])
        src = os.path.join(job_dir(job["id"]), "src.mp4")
        if plan.get("thumb") and os.path.exists(src):
            plan["thumb"]["text"] = m.group(1).strip()
            send_thumb(job, plan, src, job_dir(job["id"]))
            db.update(job["id"], script=plan)
        return
    links = []
    for line in text.splitlines():                     # one link per line, optional "Tên: link"
        u = URL_RE.search(line)
        if u and "shopee" in u.group(0):
            label = line[:u.start()].strip().rstrip(":-–").strip()
            links.append(f"{label}: {u.group(0)}" if label else u.group(0))
    if links:
        links = links[:drive.MAX_LINKS]
        db.update(job["id"], product_link="\n".join(links))
        tg.send_text(f"🔗 Đã gắn {len(links)} link cho #{job['id']}. Bấm Duyệt để đăng.", reply_to=job["tg_message_id"])
    elif job.get("mode") in ("music", "plain") and job["status"] == "waiting_approval":
        # music / goc videos have no AI caption: the owner's reply text becomes the Facebook caption
        plan = json.loads(job["script_json"])
        plan["post_caption"] = text
        db.update(job["id"], script=plan)
        tg.send_text(f"📝 Đã lưu caption cho #{job['id']}:\n{text}\n\nBấm ✅ Duyệt & đăng là bot đăng kèm caption này. "
                     "Reply lại câu khác thì bot thay bằng câu mới.", reply_to=job["tg_message_id"])
    elif job["status"] in ("waiting_approval", "awaiting_note", "waiting_text"):
        tg.clear_buttons(job["tg_message_id"])
        start_rewrite(job, text)


def listener():
    offset = 0
    while True:
        for u in tg.updates(offset):
            offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    handle_callback(u["callback_query"])
                elif "message" in u:
                    handle_message(u["message"])
            except Exception:
                traceback.print_exc()


def main():
    db.init()
    try:
        cleanup()                                   # frees space first, in case the volume is full
    except Exception as e:
        log("cleanup failed:", e)
    db.reset_stuck()
    log("bot started · TTS:", config.TTS_PROVIDER, "· model:", config.CLAUDE_MODEL, "· FB:", config.FB_ENABLED)
    tg.send_text("🤖 Bot video Shopee đã khởi động.")
    threading.Thread(target=listener, daemon=True).start()
    worker()


if __name__ == "__main__":
    main()
