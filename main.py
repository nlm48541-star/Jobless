# -*- coding: utf-8 -*-
import json, os, re, shutil, traceback
from PIL import Image

from feed_manager import (
    check_new_articles_and_prepare_folders, clean_filename, is_forbidden_article,
    WORKSPACE_DIR, scrape_article_content_and_images
)
from ai_service import generate_job_content_with_data, clean_title_for_display
from audio_engine import generate_voiceover_batch_pipeline
from thumbnail import generate_dynamic_thumbnail
from video_editor import render_video_slideshow
from motion_renderer import render_motion_video
from youtube_uploader import get_youtube_service, upload_to_youtube
from manual_processor import prepare_manual_drive_job, finalize_manual_drive_job

TMP_DIR = "temp_assets"
LIVESTREAM_DIR = "workspace_live"
HISTORY_FILE = os.path.join(WORKSPACE_DIR, "history.txt")

# Kaggle nfe=64 যাতে কখনোই ৪০ মিনিট না ছাড়ায়, সেজন্য রানের সবগুলো ভিডিওকে ছোট ছোট ব্যাচে ভাগ করে প্রসেস করা হয় (মোট ভিডিওর কোনো লিমিট নেই)
TTS_BATCH_MAX_VIDEOS = 4
TTS_BATCH_CHAR_BUDGET = 11000


def _load_segment_timings(audio_path):
    t_path = str(audio_path) + ".timings.json"
    if os.path.exists(t_path):
        try:
            with open(t_path, "r", encoding="utf-8") as tf:
                data = json.load(tf)
                segs = data.get("segments")
                if isinstance(segs, list) and segs:
                    return segs
        except Exception:
            pass
    return None


def _load_ai_cache(folder_path):
    cache_path = os.path.join(folder_path, "_ai_cache.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as cf:
                data = json.load(cf)
            if (
                isinstance(data, dict)
                and data.get("opt_title")
                and data.get("voiceover_script")
                and isinstance(data.get("verified_data"), dict)
            ):
                return data
        except Exception:
            pass
    return None


def _save_ai_cache(folder_path, payload):
    cache_path = os.path.join(folder_path, "_ai_cache.json")
    try:
        with open(cache_path, "w", encoding="utf-8") as cf:
            json.dump(payload, cf, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _is_duplicate_title(norm_title, seen_titles):
    if not norm_title:
        return False
    for prev in seen_titles:
        if norm_title == prev:
            return True
        shorter, longer = (norm_title, prev) if len(norm_title) <= len(prev) else (prev, norm_title)
        if len(shorter) >= 55 and longer.startswith(shorter):
            return True
    return False


def add_to_history(entry_text):
    if not entry_text or not str(entry_text).strip():
        return
    clean_val = str(entry_text).strip()
    existing_records = set()
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as hf:
                existing_records = {line.strip().lower() for line in hf if line.strip()}
        except Exception:
            pass

    if clean_val.lower() not in existing_records:
        try:
            os.makedirs(WORKSPACE_DIR, exist_ok=True)
            with open(HISTORY_FILE, "a", encoding="utf-8") as hf:
                hf.write(f"{clean_val}\n")
            print(f"📝 [HISTORY] Saved: '{clean_val[:60]}'")
        except Exception:
            pass


def prepare_single_workspace_job(folder_name, seen_links, seen_titles, idx_label=""):
    folder_path = os.path.join(WORKSPACE_DIR, folder_name)
    if not os.path.isdir(folder_path):
        return None

    try:
        if is_forbidden_article(folder_name):
            shutil.rmtree(folder_path, ignore_errors=True)
            return None

        existing_audio_file, txt_path, link_path, article_txt_path = None, None, None, None
        custom_thumb_path = None
        img_files = []

        for file in sorted(os.listdir(folder_path)):
            f_lower = file.lower()
            ext = f_lower.split('.')[-1]

            if ext in ['mp3', 'wav', 'm4a', 'aac']:
                existing_audio_file = file
            elif f_lower == "title.txt":
                txt_path = os.path.join(folder_path, file)
            elif f_lower == "link.txt":
                link_path = os.path.join(folder_path, file)
            elif f_lower == "article.txt":
                article_txt_path = os.path.join(folder_path, file)
            elif any(k in f_lower for k in ["thumbnail", "thumb"]) and ext in ['jpg', 'jpeg', 'png', 'webp']:
                custom_thumb_path = os.path.join(folder_path, file)
                continue
            elif ext in ['jpg', 'jpeg', 'png', 'webp']:
                img_files.append(os.path.join(folder_path, file))

        raw_title = folder_name
        if txt_path and os.path.exists(txt_path):
            try:
                with open(txt_path, 'r', encoding='utf-8') as tf:
                    raw_title = tf.read().strip()
            except Exception:
                pass

        article_link = ""
        if link_path and os.path.exists(link_path):
            try:
                with open(link_path, 'r', encoding='utf-8') as lf:
                    article_link = lf.read().strip()
            except Exception:
                pass

        # একই লিংক বা কাছাকাছি ট্রাংকেটেড ডুপ্লিকেট ফোল্ডার বাদ দেওয়া
        norm_link = article_link.lower().strip()
        norm_title = re.sub(r'\s+', ' ', clean_title_for_display(raw_title)).strip().lower()
        if (norm_link and norm_link in seen_links) or _is_duplicate_title(norm_title, seen_titles):
            print(f"🧹 [DUPLICATE SKIPPED] Removing duplicate folder '{folder_name}'")
            shutil.rmtree(folder_path, ignore_errors=True)
            return None

        if norm_link:
            seen_links.add(norm_link)
        if norm_title:
            seen_titles.append(norm_title)

        article_text = ""
        if article_txt_path and os.path.exists(article_txt_path):
            try:
                with open(article_txt_path, 'r', encoding='utf-8') as af:
                    article_text = af.read().strip()
            except Exception:
                pass
        elif article_link:
            _, article_text, _ = scrape_article_content_and_images(article_link)

        if not img_files and (not article_text or len(article_text.strip()) < 100):
            shutil.rmtree(folder_path, ignore_errors=True)
            return None

        if is_forbidden_article(raw_title):
            shutil.rmtree(folder_path, ignore_errors=True)
            return None

        use_motion = (len(img_files) == 0)
        source_text = article_text if article_text else raw_title
        mode_label = "🎬 MOTION GRAPHICS" if use_motion else "🖼️ CIRCULAR SLIDESHOW"

        cached = _load_ai_cache(folder_path)
        if cached:
            print(f"\n♻️ [AI CACHE HIT {idx_label} | {mode_label}]: {folder_name}")
            opt_title = cached["opt_title"]
            voiceover_script = cached["voiceover_script"]
            thumb_meta = cached.get("thumb_meta") or {}
            video_desc = cached.get("video_desc") or opt_title
            video_tags = cached.get("video_tags") or []
            verified_data = cached["verified_data"]
        else:
            print(f"\n========== [SCRIPT PHASE {idx_label} | {mode_label}]: {folder_name} ==========")
            opt_title, voiceover_script, thumb_meta, video_desc, video_tags, verified_data = generate_job_content_with_data(
                raw_title, source_text, img_files if img_files else None
            )
            if opt_title and voiceover_script and len(voiceover_script.split()) >= 25:
                _save_ai_cache(folder_path, {
                    "opt_title": opt_title,
                    "voiceover_script": voiceover_script,
                    "thumb_meta": thumb_meta,
                    "video_desc": video_desc,
                    "video_tags": video_tags,
                    "verified_data": verified_data,
                })

        if not opt_title or not voiceover_script or len(voiceover_script.split()) < 25:
            print(f"🛑 [CANCELLED] Full script generation failed for '{folder_name}'.")
            return None

        script_segments = verified_data.get("script_segments") if isinstance(verified_data, dict) else None

        return {
            "folder_name": folder_name,
            "folder_path": folder_path,
            "raw_title": raw_title,
            "article_link": article_link,
            "video_title": opt_title,
            "voiceover_script": voiceover_script,
            "script_segments": script_segments,
            "thumb_meta": thumb_meta,
            "video_desc": video_desc,
            "video_tags": video_tags,
            "verified_data": verified_data,
            "use_motion_graphics": use_motion,
            "img_files": img_files,
            "custom_thumb_path": custom_thumb_path,
            "existing_audio_file": existing_audio_file,
        }
    except Exception:
        traceback.print_exc()
        return None


def finalize_workspace_video_job(yt, job, audio_path):
    """অডিও ও সেগমেন্ট টাইমস্ট্যাম্প পাওয়ার পর স্লাইডশো অথবা মোশন গ্রাফিক্স ভিডিও রেন্ডার ও আপলোড"""
    folder_name = job["folder_name"]
    folder_path = job["folder_path"]
    os.makedirs(TMP_DIR, exist_ok=True)

    thumbnail_path = os.path.join(TMP_DIR, "thumbnail.jpg")
    if os.path.exists(thumbnail_path):
        os.remove(thumbnail_path)

    custom_thumb_path = job["custom_thumb_path"]
    if custom_thumb_path and os.path.exists(custom_thumb_path):
        with Image.open(custom_thumb_path) as c_thumb:
            c_thumb.convert("RGB").save(thumbnail_path, "JPEG", quality=100, subsampling=0)
    else:
        generate_dynamic_thumbnail(job["raw_title"], thumbnail_path, thumb_meta=job["thumb_meta"])

    out_video_file = os.path.join(TMP_DIR, "final_out.mp4")
    if os.path.exists(out_video_file):
        os.remove(out_video_file)

    segment_timings = _load_segment_timings(audio_path)

    if job.get("use_motion_graphics"):
        print(f"🎬 Rendering 16:9 Motion Graphics Video for '{folder_name}'...")
        render_motion_video(
            job["verified_data"], job["voiceover_script"], job["video_title"],
            audio_path, out_video_file, is_vertical=False, segment_timings=segment_timings
        )
    else:
        print(f"Rendering 16:9 Circular Video for '{folder_name}'...")
        render_video_slideshow(audio_path, job["img_files"], out_video_file, is_vertical=False)

    upload_success = upload_to_youtube(
        yt, out_video_file, job["video_title"],
        thumbnail_path if os.path.exists(thumbnail_path) else None,
        description=job["video_desc"], tags=job["video_tags"], schedule_upload=True
    )

    if upload_success:
        add_to_history(job["raw_title"])
        if job["article_link"]:
            add_to_history(job["article_link"])

        try:
            os.makedirs(LIVESTREAM_DIR, exist_ok=True)
            safe_name = clean_filename(job["video_title"])[:45].strip()
            live_video_file = os.path.join(LIVESTREAM_DIR, f"{safe_name}.mp4")
            if job.get("use_motion_graphics"):
                render_motion_video(
                    job["verified_data"], job["voiceover_script"], job["video_title"],
                    audio_path, live_video_file, is_vertical=True, segment_timings=segment_timings
                )
            else:
                render_video_slideshow(audio_path, job["img_files"], live_video_file, is_vertical=True)
        except Exception:
            pass

        shutil.rmtree(folder_path, ignore_errors=True)
        print(f"✅ Folder '{folder_name}' successfully uploaded.\n")


def process_shorts_folder(yt):
    shorts_dir = None
    if os.path.exists(WORKSPACE_DIR):
        for f in os.listdir(WORKSPACE_DIR):
            if f.lower() == "shorts" and os.path.isdir(os.path.join(WORKSPACE_DIR, f)):
                shorts_dir = os.path.join(WORKSPACE_DIR, f)
                break
    if not shorts_dir:
        return

    for file in os.listdir(shorts_dir):
        if file == ".keep":
            continue
        file_path = os.path.join(shorts_dir, file)
        if os.path.isdir(file_path):
            continue

        ext = file.lower().split('.')[-1]
        if ext in ['mp4', 'mov', 'mkv', 'avi']:
            video_title = os.path.splitext(file)[0]
            upload_success = upload_to_youtube(
                yt, file_path, video_title, thumbnail_path=None,
                description=video_title, tags=None, schedule_upload=True
            )
            if upload_success:
                add_to_history(f"[SHORTS] {video_title}")
                try:
                    os.remove(file_path)
                except Exception:
                    pass


if __name__ == "__main__":
    print("\n====== [ Google Drive Bot Active | Unlimited Micro-Batch Segmented Sync Engine ] ======\n")
    try:
        os.makedirs(TMP_DIR, exist_ok=True)
        yt_service = get_youtube_service()

        manual_job = None
        try:
            manual_job = prepare_manual_drive_job()
        except Exception:
            traceback.print_exc()

        try:
            check_new_articles_and_prepare_folders()
        except Exception:
            traceback.print_exc()

        candidate_folders = []
        if os.path.exists(WORKSPACE_DIR):
            candidate_folders = [
                f for f in sorted(os.listdir(WORKSPACE_DIR))
                if os.path.isdir(os.path.join(WORKSPACE_DIR, f)) and f.lower() != "shorts"
            ]

        print(f"📂 Total candidate folders queued for this run: {len(candidate_folders)} (No limit)")

        seen_links = set()
        seen_titles = []
        cursor = 0
        batch_num = 0
        manual_pending = manual_job is not None
        manual_audio_target = None

        # সবগুলো ভিডিওকে ৪টি করে স্মার্ট মাইক্রো-ব্যাচে প্রসেস, রেন্ডার ও আপলোড করা
        while manual_pending or cursor < len(candidate_folders):
            batch_num += 1
            batch_jobs = []
            batch_tasks = []
            batch_tts_chars = 0
            include_manual_now = False

            if manual_pending:
                manual_pending = False
                include_manual_now = True
                if manual_job["custom_audio_file"]:
                    manual_audio_target = manual_job["custom_audio_file"]
                    print(f"🎵 [MANUAL PRE-EXISTING AUDIO] Using '{os.path.basename(manual_audio_target)}'")
                else:
                    manual_audio_target = os.path.join(TMP_DIR, "manual_voiceover.wav")
                    batch_tasks.append({
                        "filename": "manual_voiceover.wav",
                        "text": manual_job["voiceover_script"],
                        "segments": manual_job.get("script_segments") if manual_job.get("use_motion_graphics") else None,
                        "target_path": manual_audio_target,
                        "timings_target_path": manual_audio_target + ".timings.json",
                    })
                    batch_tts_chars += len(manual_job["voiceover_script"])

            while cursor < len(candidate_folders) and len(batch_jobs) < TTS_BATCH_MAX_VIDEOS:
                if batch_tasks and batch_tts_chars >= TTS_BATCH_CHAR_BUDGET:
                    break

                folder_name = candidate_folders[cursor]
                cursor += 1
                job = prepare_single_workspace_job(
                    folder_name, seen_links, seen_titles,
                    idx_label=f"{cursor}/{len(candidate_folders)}"
                )
                if not job:
                    continue

                batch_jobs.append(job)
                if job["existing_audio_file"]:
                    job["audio_target"] = os.path.join(job["folder_path"], job["existing_audio_file"])
                    print(f"🎵 [PRE-EXISTING AUDIO] Using '{job['existing_audio_file']}' for '{job['folder_name']}'")
                else:
                    target_wav = os.path.join(job["folder_path"], "voiceover.wav")
                    job["audio_target"] = target_wav
                    batch_tasks.append({
                        "filename": f"b{batch_num}_{len(batch_tasks)}_voiceover.wav",
                        "text": job["voiceover_script"],
                        "segments": job.get("script_segments") if job.get("use_motion_graphics") else None,
                        "target_path": target_wav,
                        "timings_target_path": target_wav + ".timings.json",
                    })
                    batch_tts_chars += len(job["voiceover_script"])

            if not include_manual_now and not batch_jobs:
                continue

            print(f"\n==================== [MICRO-BATCH #{batch_num} | Videos: {len(batch_jobs) + (1 if include_manual_now else 0)} | TTS Tasks: {len(batch_tasks)}] ====================")

            if batch_tasks:
                batch_work_dir = os.path.join(TMP_DIR, f"batch_audio_{batch_num}")
                generate_voiceover_batch_pipeline(batch_tasks, batch_work_dir)
                shutil.rmtree(batch_work_dir, ignore_errors=True)

            if include_manual_now and manual_audio_target and os.path.exists(manual_audio_target):
                try:
                    finalize_manual_drive_job(yt_service, manual_job, manual_audio_target)
                except Exception:
                    traceback.print_exc()

            for job in batch_jobs:
                audio_target = job.get("audio_target")
                if not audio_target or not os.path.exists(audio_target):
                    print(f"⚠️ Audio missing for '{job['folder_name']}'. Skipping.")
                    continue
                try:
                    finalize_workspace_video_job(yt_service, job, audio_target)
                except Exception:
                    traceback.print_exc()

        try:
            process_shorts_folder(yt_service)
        except Exception:
            traceback.print_exc()

    except Exception:
        traceback.print_exc()
    finally:
        if os.path.exists(TMP_DIR):
            shutil.rmtree(TMP_DIR, ignore_errors=True)
        print("\nAll Tasks Finalized Perfectly.\n======================================")
