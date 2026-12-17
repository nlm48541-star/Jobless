# -*- coding: utf-8 -*-
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path
from typing import Dict, List, Optional

KAGGLE_USERNAME = os.environ.get("KAGGLE_USERNAME", "yusufadnan").strip() or "yusufadnan"
KERNEL_SLUG_BASE = os.environ.get("KAGGLE_WORKER_SLUG", "indicf5-tts-worker").strip() or "indicf5-tts-worker"
DATASET_SLUG = os.environ.get("KAGGLE_DATASET_SLUG", "yusufadnan/indicf5-bd-fast").strip() or "yusufadnan/indicf5-bd-fast"


class KaggleQuotaExceededError(RuntimeError):
    pass


_GPU_WORKER_TEMPLATE = r'''import json
import os
import sys
from pathlib import Path

os.environ["MPLBACKEND"] = "Agg"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"

bundle_dir = Path(sys.argv[1])
ref_wav = sys.argv[2]
ref_text = sys.argv[3]
jobs_path = sys.argv[4]
worker_id = int(sys.argv[5])
num_workers = int(sys.argv[6])
speech_speed = float(sys.argv[7])
nfe_step = int(sys.argv[8])

sys.path.insert(0, str(bundle_dir))
import numpy as np
import soundfile as sf
import torch
import torchaudio

torch.backends.cudnn.benchmark = True


def _patched_load(fp, **kw):
    d, sr = sf.read(str(fp), dtype="float32")
    d = d[np.newaxis, :] if d.ndim == 1 else d.T
    return torch.from_numpy(d), sr


torchaudio.load = _patched_load

from safetensors.torch import load_file
from f5_tts.infer.utils_infer import (
    get_tokenizer,
    infer_process,
    load_vocoder,
    n_mel_channels,
    preprocess_ref_audio_text,
)
from f5_tts.model import CFM, DiT

device = "cuda" if torch.cuda.is_available() else "cpu"
vmap, vsize = get_tokenizer(str(bundle_dir / "vocab.txt"), "custom")
model = CFM(
    transformer=DiT(
        dim=1024, depth=22, heads=16, ff_mult=2,
        text_dim=512, conv_layers=4, text_num_embeds=vsize, mel_dim=n_mel_channels,
    ),
    mel_spec_kwargs=dict(
        n_fft=1024, hop_length=256, win_length=1024,
        n_mel_channels=n_mel_channels, target_sample_rate=24000, mel_spec_type="vocos",
    ),
    odeint_kwargs=dict(method="euler"),
    vocab_char_map=vmap,
)

st_path = bundle_dir / "indicf5_bd_ema.safetensors"
if st_path.exists():
    cleaned = load_file(str(st_path))
else:
    ckpt = torch.load(str(bundle_dir / "model_40000.pt"), map_location="cpu", weights_only=False)
    raw_sd = ckpt.get("ema_model_state_dict", ckpt.get("model_state_dict", ckpt))
    cleaned = {
        (k[10:] if k.startswith("ema_model.") else (k[7:] if k.startswith("module.") else k)): v
        for k, v in raw_sd.items()
        if k not in ("initted", "step")
    }

model.load_state_dict(cleaned, strict=False)
model = model.float().to(device).eval()

vocoder = load_vocoder(vocoder_name="vocos", is_local=True, local_path=str(bundle_dir / "vocos"), device=device)
clean_ref, clean_ref_txt = preprocess_ref_audio_text(ref_wav, ref_text)

all_jobs = json.loads(Path(jobs_path).read_text(encoding="utf-8"))
my_jobs = [job for idx, job in enumerate(all_jobs) if idx % num_workers == worker_id]
print(f"[Worker {worker_id}] Assigned {len(my_jobs)} / {len(all_jobs)} chunks on {device} (nfe={nfe_step}, speed={speech_speed})")

for job in my_jobs:
    wav_seg, sr_final, _ = infer_process(
        clean_ref, clean_ref_txt, job["text"], model, vocoder,
        mel_spec_type="vocos", nfe_step=nfe_step, speed=speech_speed, device=device,
    )
    sf.write(job["out_path"], np.asarray(wav_seg, dtype=np.float32).reshape(-1), sr_final)

print(f"[Worker {worker_id}] Done!")
'''


_MAIN_RUNNER_TEMPLATE = r'''import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
import zlib
from pathlib import Path

os.environ["MPLBACKEND"] = "Agg"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"

t_boot = time.time()

# ১. প্রাইভেট ডাটাসেট পাথ খুঁজে বের করা (safetensors বা pt উভয়ই সাপোর্ট করে)
BUNDLE_DIR = None
for fname in ("indicf5_bd_ema.safetensors", "model_40000.pt"):
    for p in Path("/kaggle/input").rglob(fname):
        BUNDLE_DIR = p.parent
        break
    if BUNDLE_DIR is not None:
        break

if BUNDLE_DIR is None:
    raise FileNotFoundError("indicf5-bd-fast / indicf5-bd-bundle ডাটাসেট খুঁজে পাওয়া যায়নি!")

# ২. অফলাইন wheels ইনস্টল
wheels = sorted(str(p) for p in (BUNDLE_DIR / "wheels").glob("*.whl"))
if wheels:
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "--no-index", "--no-deps", *wheels],
        check=True,
    )

sys.path.insert(0, str(BUNDLE_DIR))

import numpy as np
import soundfile as sf
import torch

TASKS = json.loads(zlib.decompress(base64.b64decode(__TASKS_Z_B64__)).decode("utf-8"))
REF_AUDIO_B64 = __REF_AUDIO_B64__
REF_EXT = __REF_EXT__
CUSTOM_REF_TEXT = zlib.decompress(base64.b64decode(__REF_TEXT_Z_B64__)).decode("utf-8")
DEFAULT_VOICE = __DEFAULT_VOICE__
SPEECH_SPEED = __SPEECH_SPEED__
NFE_STEP = __NFE_STEP__
GPU_WORKER_CODE = base64.b64decode(__GPU_WORKER_B64__).decode("utf-8")

# ৩. রেফারেন্স অডিও সেটআপ (২৪ kHz মনো WAV)
if REF_AUDIO_B64:
    raw_ref = Path(f"/tmp/custom_ref_raw{REF_EXT}")
    raw_ref.write_bytes(base64.b64decode(REF_AUDIO_B64))
    ref_wav = Path("/tmp/custom_ref_24k.wav")
    if shutil.which("ffmpeg"):
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw_ref), "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(ref_wav)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    else:
        try:
            _data, _sr = sf.read(str(raw_ref), dtype="float32")
            if _data.ndim > 1:
                _data = _data.mean(axis=1)
            if int(_sr) != 24000:
                from scipy.signal import resample_poly
                _g = math.gcd(int(_sr), 24000)
                _data = resample_poly(_data, 24000 // _g, int(_sr) // _g).astype(np.float32)
            sf.write(str(ref_wav), _data, 24000)
        except Exception:
            from pydub import AudioSegment
            AudioSegment.from_file(str(raw_ref)).set_frame_rate(24000).set_channels(1).export(str(ref_wav), format="wav")
    ref_text = CUSTOM_REF_TEXT.strip()
else:
    voice_file = "ref_female.wav" if DEFAULT_VOICE == "female" else "ref_male.wav"
    ref_wav = BUNDLE_DIR / "ref_voice" / voice_file
    ref_text = (BUNDLE_DIR / "ref_voice" / "ref_text.txt").read_text(encoding="utf-8").strip()

ref_dur = sf.info(str(ref_wav)).duration
avail_sec = max(10.0, 26.0 - ref_dur)
MAX_CHARS = int(min(240, max(140, avail_sec * 13)))


def split_bengali_for_indicf5(text: str, max_chars: int = MAX_CHARS):
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    raw_sents = [s.strip() for s in re.split(r"(?<=[।\.\?\!\n])\s*", text) if s.strip()]
    pieces = []
    for s in raw_sents:
        if len(s) <= max_chars:
            pieces.append(s)
        else:
            sub_parts = [p.strip() for p in re.split(r"(?<=[,;—\-])\s*", s) if p.strip()]
            for sp in sub_parts:
                if len(sp) <= max_chars:
                    pieces.append(sp)
                else:
                    words = sp.split()
                    cur = ""
                    for w in words:
                        if len(cur) + len(w) + 1 <= max_chars:
                            cur = f"{cur} {w}".strip()
                        else:
                            if cur:
                                pieces.append(cur)
                            cur = w
                    if cur:
                        pieces.append(cur)

    merged = []
    buf = ""
    for p in pieces:
        if not buf:
            buf = p
        elif len(buf) + len(p) + 1 <= max_chars:
            buf = f"{buf} {p}"
        else:
            if len(buf) < 28:
                buf = f"{buf} {p}"
            else:
                merged.append(buf)
                buf = p
    if buf:
        if merged and len(buf) < 28 and len(merged[-1]) + len(buf) + 1 <= max_chars + 35:
            merged[-1] = f"{merged[-1]} {buf}"
        else:
            merged.append(buf)
    return merged


# ৪. সব ভিডিও এবং প্রতি সেগমেন্টের চাংক একটি প্যারালাল তালিকায় সাজানো
CHUNKS_DIR = Path("/tmp/all_chunks")
CHUNKS_DIR.mkdir(parents=True, exist_ok=True)
flat_jobs = []
task_seg_chunks = {}

for t_idx, item in enumerate(TASKS):
    fname = item["filename"]
    segs = item.get("segments")
    if segs and isinstance(segs, list):
        seg_entries = []
        for s_idx, seg in enumerate(segs):
            seg_id = str(seg.get("id", f"seg_{s_idx}"))
            chunks = split_bengali_for_indicf5(str(seg.get("text", "")).strip(), max_chars=MAX_CHARS)
            chunk_paths = []
            for c_idx, ch in enumerate(chunks):
                c_path = str(CHUNKS_DIR / f"t{t_idx}_s{s_idx:03d}_c{c_idx:04d}.wav")
                flat_jobs.append({"text": ch, "out_path": c_path})
                chunk_paths.append(c_path)
            seg_entries.append((seg_id, chunk_paths))
        task_seg_chunks[fname] = (True, seg_entries)
    else:
        chunks = split_bengali_for_indicf5(str(item.get("text", "")).strip(), max_chars=MAX_CHARS)
        chunk_paths = []
        for c_idx, ch in enumerate(chunks):
            c_path = str(CHUNKS_DIR / f"t{t_idx}_c{c_idx:04d}.wav")
            flat_jobs.append({"text": ch, "out_path": c_path})
            chunk_paths.append(c_path)
        task_seg_chunks[fname] = (False, [("__full__", chunk_paths)])

jobs_file = Path("/tmp/flat_jobs.json")
jobs_file.write_text(json.dumps(flat_jobs, ensure_ascii=False), encoding="utf-8")

worker_py = Path("/tmp/gpu_chunk_worker.py")
worker_py.write_text(GPU_WORKER_CODE, encoding="utf-8")

# ৫. ডুয়াল-GPU প্যারালাল রান
num_gpus = torch.cuda.device_count() if torch.cuda.is_available() else 1
num_workers = 2 if (num_gpus >= 2 and len(flat_jobs) >= 2) else 1
print(f"⚡ Boot & Setup: {round(time.time() - t_boot, 1)}s | GPUs: {num_gpus} | Workers: {num_workers} | Chunks: {len(flat_jobs)} | nfe_step: {NFE_STEP} | RefDur: {ref_dur:.1f}s")

if flat_jobs:
    procs = []
    for wid in range(num_workers):
        env = os.environ.copy()
        w_tmp = Path(f"/tmp/w_{wid}_tmp")
        w_tmp.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(w_tmp)
        env["TEMP"] = str(w_tmp)
        env["TMP"] = str(w_tmp)
        if torch.cuda.is_available():
            env["CUDA_VISIBLE_DEVICES"] = str(wid)
        p = subprocess.Popen(
            [
                sys.executable, str(worker_py),
                str(BUNDLE_DIR), str(ref_wav), ref_text, str(jobs_file),
                str(wid), str(num_workers), str(SPEECH_SPEED), str(NFE_STEP),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        procs.append((wid, p))

    for wid, p in procs:
        out, _ = p.communicate()
        print(f"--- Worker {wid} Log ---")
        print(out)
        if p.returncode != 0:
            raise RuntimeError(f"GPU Worker {wid} failed with exit code {p.returncode}")

# ৬. সেগমেন্ট অনুযায়ী অডিও জোড়া দিয়ে মূল WAV + নিখুঁত timings.json ও ZIP তৈরি
out_dir = Path("/tmp/generated_wavs")
out_dir.mkdir(parents=True, exist_ok=True)
zip_path = Path("/kaggle/working/audio_bundle.zip")

with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for item in TASKS:
        fname = item["filename"]
        is_segmented, seg_entries = task_seg_chunks[fname]
        sr_final = 24000
        all_parts = []
        intra_pause = np.zeros(int(sr_final * 0.12), dtype=np.float32)
        inter_pause = np.zeros(int(sr_final * 0.28), dtype=np.float32)
        seg_timings = []
        cursor_samples = 0
        total_segs = len(seg_entries)

        for s_idx, (seg_id, chunk_paths) in enumerate(seg_entries):
            seg_parts = []
            for idx_c, cp in enumerate(chunk_paths):
                seg_arr, sr_final = sf.read(cp, dtype="float32")
                seg_parts.append(np.asarray(seg_arr, dtype=np.float32).reshape(-1))
                if idx_c < len(chunk_paths) - 1:
                    seg_parts.append(intra_pause)

            if seg_parts:
                seg_wav = np.concatenate(seg_parts) if len(seg_parts) > 1 else seg_parts[0]
            else:
                seg_wav = np.zeros(int(sr_final * 0.5), dtype=np.float32)

            seg_start = cursor_samples / float(sr_final)
            all_parts.append(seg_wav)
            cursor_samples += len(seg_wav)

            if s_idx < total_segs - 1:
                all_parts.append(inter_pause)
                cursor_samples += len(inter_pause)

            seg_end = cursor_samples / float(sr_final)
            seg_timings.append({
                "id": seg_id,
                "start": round(seg_start, 4),
                "end": round(seg_end, 4),
                "duration": round(seg_end - seg_start, 4),
            })

        final_wav = np.concatenate(all_parts) if len(all_parts) > 1 else all_parts[0]
        wav_path = out_dir / fname
        sf.write(str(wav_path), final_wav, sr_final)
        zf.write(wav_path, arcname=fname)

        if is_segmented:
            timings_fname = item.get("timings_filename") or f"{fname}.timings.json"
            timings_path = out_dir / timings_fname
            timings_payload = {
                "sample_rate": int(sr_final),
                "total_duration": round(len(final_wav) / float(sr_final), 4),
                "segments": seg_timings,
            }
            timings_path.write_text(json.dumps(timings_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            zf.write(timings_path, arcname=timings_fname)

print(f"✅ Total Dual-GPU Wall Time: {round(time.time() - t_boot, 1)}s")
'''


def _get_kaggle_accounts() -> List[tuple[str, Optional[str]]]:
    """একাধিক Kaggle অ্যাকাউন্ট (KAGGLE_ACCOUNTS="user1:token1\nuser2:token2") অথবা ডিফল্ট একক অ্যাকাউন্ট রিটার্ন করে"""
    raw_multi = os.environ.get("KAGGLE_ACCOUNTS", "").strip()
    accounts: List[tuple[str, Optional[str]]] = []
    if raw_multi:
        for line in raw_multi.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            uname, tok = line.split(":", 1)
            if uname.strip() and tok.strip():
                accounts.append((uname.strip(), tok.strip()))
    if not accounts:
        tok = os.environ.get("KAGGLE_API_TOKEN", "").strip() or None
        accounts.append((KAGGLE_USERNAME, tok))
    return accounts


def _run_kaggle(args: List[str], stdin_text: Optional[str] = None, env_override: Optional[Dict[str, str]] = None) -> str:
    env = os.environ.copy()
    if env_override:
        env.update(env_override)
    if not env.get("KAGGLE_API_TOKEN") and not (Path.home() / ".kaggle" / "kaggle.json").exists():
        raise RuntimeError("KAGGLE_API_TOKEN সেট করা নেই! GitHub Secrets-এ KAGGLE_API_TOKEN যোগ করুন।")
    cmd = [sys.executable, "-m", "kaggle", *args]
    proc = subprocess.run(
        cmd,
        input=stdin_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Kaggle CLI ত্রুটি ({' '.join(args)}):\n{proc.stdout}")
    return proc.stdout


def _delete_kernel_safely(kernel_id: str, env_override: Optional[Dict[str, str]] = None):
    """আটকে থাকা বা পুরনো জব ডিলিট করে GPU স্লট ফ্রি করে"""
    try:
        _run_kaggle(["kernels", "delete", kernel_id, "-y"], stdin_text="yes\n", env_override=env_override)
        print(f"🧹 [Kaggle Cleanup] Deleted kernel '{kernel_id}' to free GPU slot.")
        time.sleep(5)
    except Exception:
        pass


def _cleanup_stale_workers(username: str, env_override: Optional[Dict[str, str]] = None):
    """আগের কোনো রানে জব QUEUED হয়ে থাকলে সেটি পরিষ্কার করে"""
    for suffix in ("", "-r2", "-r3"):
        kid = f"{username}/{KERNEL_SLUG_BASE}{suffix}"
        try:
            st = _run_kaggle(["kernels", "status", kid], env_override=env_override).lower()
            if any(x in st for x in ("queued", "running", "error", "cancel")):
                _delete_kernel_safely(kid, env_override=env_override)
        except Exception:
            pass


def _find_repo_reference_voice() -> tuple[Optional[Path], str]:
    """রিপোজিটরির ref_voice/ ফোল্ডার থেকে কাস্টম রেফারেন্স অডিও ও টেক্সট খুঁজে বের করে"""
    env_audio = os.environ.get("KAGGLE_REF_AUDIO_PATH", "").strip()
    env_text = os.environ.get("KAGGLE_REF_TEXT", "").strip()
    if env_audio and Path(env_audio).exists() and env_text:
        return Path(env_audio), env_text

    ref_dir = Path("ref_voice")
    if ref_dir.exists():
        txt_file = ref_dir / "ref_text.txt"
        ref_txt = txt_file.read_text(encoding="utf-8").strip() if txt_file.exists() else ""
        for ext in ("wav", "mp3", "m4a", "ogg", "flac"):
            cand = ref_dir / f"ref.{ext}"
            if cand.exists() and ref_txt:
                return cand, ref_txt
        for f in sorted(ref_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in {".wav", ".mp3", ".m4a", ".ogg", ".flac"} and ref_txt:
                return f, ref_txt
    return None, ""


def _prepare_compact_ref_audio(rp: Path) -> tuple[bytes, str]:
    """
    Kaggle-এর ১ MB সোর্স কোড লিমিটের মধ্যে রাখতে বড় রেফারেন্স অডিওকে
    প্রথমে লসলেস ২৪ kHz মনো FLAC এবং প্রয়োজনে MP3-তে অপ্টিমাইজ করে।
    """
    raw_bytes = rp.read_bytes()
    orig_ext = rp.suffix.lower() or ".wav"
    if len(raw_bytes) <= 420_000:
        return raw_bytes, orig_ext

    if not shutil.which("ffmpeg"):
        print(f"⚠️ ffmpeg পাওয়া যায়নি; {len(raw_bytes)/1024:.1f} KB মূল অডিও সরাসরি পাঠানো হচ্ছে।")
        return raw_bytes, orig_ext

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        flac_out = td_path / "ref_24k.flac"
        res_flac = subprocess.run(
            ["ffmpeg", "-y", "-i", str(rp), "-vn", "-ar", "24000", "-ac", "1", "-c:a", "flac", str(flac_out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if res_flac.returncode == 0 and flac_out.exists():
            f_bytes = flac_out.read_bytes()
            if 1000 < len(f_bytes) <= 450_000:
                print(f"🗜️ [Kaggle TTS] Compacted ref audio {len(raw_bytes)/1024:.1f} KB -> {len(f_bytes)/1024:.1f} KB (24kHz mono FLAC)")
                return f_bytes, ".flac"

        best_bytes = None
        for br in ("128k", "96k", "64k"):
            mp3_out = td_path / f"ref_{br}.mp3"
            res_mp3 = subprocess.run(
                ["ffmpeg", "-y", "-i", str(rp), "-vn", "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", br, str(mp3_out)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if res_mp3.returncode == 0 and mp3_out.exists():
                m_bytes = mp3_out.read_bytes()
                if len(m_bytes) > 1000:
                    best_bytes = m_bytes
                    if len(m_bytes) <= 450_000:
                        print(f"🗜️ [Kaggle TTS] Compacted ref audio {len(raw_bytes)/1024:.1f} KB -> {len(m_bytes)/1024:.1f} KB (24kHz mono MP3 {br})")
                        return m_bytes, ".mp3"
        if best_bytes:
            print(f"🗜️ [Kaggle TTS] Compacted ref audio {len(raw_bytes)/1024:.1f} KB -> {len(best_bytes)/1024:.1f} KB (MP3)")
            return best_bytes, ".mp3"

    return raw_bytes, orig_ext


def _build_worker_script(
    tasks: List[Dict],
    ref_audio_b64: str,
    ref_ext: str,
    ref_text: str,
    default_voice: str,
    speech_speed: float = 0.93,
    nfe_step: int = 64,
) -> str:
    tasks_raw = json.dumps(tasks, ensure_ascii=False).encode("utf-8")
    tasks_z_b64 = base64.b64encode(zlib.compress(tasks_raw, level=9)).decode("ascii")
    ref_text_z_b64 = base64.b64encode(zlib.compress(ref_text.encode("utf-8"), level=9)).decode("ascii")
    gpu_worker_b64 = base64.b64encode(_GPU_WORKER_TEMPLATE.encode("utf-8")).decode("ascii")

    script = _MAIN_RUNNER_TEMPLATE
    script = script.replace("__TASKS_Z_B64__", json.dumps(tasks_z_b64))
    script = script.replace("__REF_AUDIO_B64__", json.dumps(ref_audio_b64))
    script = script.replace("__REF_EXT__", json.dumps(ref_ext))
    script = script.replace("__REF_TEXT_Z_B64__", json.dumps(ref_text_z_b64))
    script = script.replace("__DEFAULT_VOICE__", json.dumps(default_voice))
    script = script.replace("__SPEECH_SPEED__", repr(float(speech_speed)))
    script = script.replace("__NFE_STEP__", repr(int(nfe_step)))
    script = script.replace("__GPU_WORKER_B64__", json.dumps(gpu_worker_b64))
    return script


def _push_with_fallback_slug(
    job_dir: Path,
    base_script: str,
    run_timeout_sec: int,
    username: str,
    env_override: Optional[Dict[str, str]] = None,
) -> str:
    """কোনো কারণে স্লাগ আটকে থাকলে বিকল্প স্লাগে পুশ করে; কোটা শেষ হলে দ্রুত জানায়"""
    suffixes = ("", "-r2", "-r3")
    last_err = None
    for suffix in suffixes:
        slug = f"{KERNEL_SLUG_BASE}{suffix}"
        kernel_id = f"{username}/{slug}"
        metadata = {
            "id": kernel_id,
            "title": f"IndicF5 TTS Worker{suffix.upper()}",
            "code_file": "tts_job.py",
            "language": "python",
            "kernel_type": "script",
            "is_private": True,
            "enable_gpu": True,
            "enable_tpu": False,
            "enable_internet": False,
            "machine_shape": "NvidiaTeslaT4",
            "dataset_sources": [DATASET_SLUG],
            "competition_sources": [],
            "kernel_sources": [],
            "model_sources": [],
        }
        (job_dir / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        (job_dir / "tts_job.py").write_text(base_script, encoding="utf-8")
        try:
            push_out = _run_kaggle(
                ["kernels", "push", "-p", str(job_dir), "-t", str(run_timeout_sec + 1200)],
                env_override=env_override,
            )
            print("  ", push_out.strip())
            low = push_out.lower()
            if "maximum weekly" in low or "quota" in low:
                raise KaggleQuotaExceededError(f"Kaggle weekly GPU quota reached for '{username}': {push_out.strip()}")
            if "kernel push error" in low or ("error" in low and "successfully pushed" not in low):
                raise RuntimeError(push_out.strip())
            return kernel_id
        except KaggleQuotaExceededError:
            raise
        except Exception as exc:
            last_err = exc
            low_exc = str(exc).lower()
            if "maximum weekly" in low_exc or "quota" in low_exc:
                raise KaggleQuotaExceededError(str(exc))
            print(f"⚠️ Slug '{kernel_id}' push failed ({exc}). Trying next slug...")
    raise RuntimeError(f"Kaggle push failed on all slugs: {last_err}")


def generate_voices_batch(
    tasks: List[Dict],
    output_dir: str | Path,
    ref_audio_path: Optional[str | Path] = None,
    ref_text: str = "",
    default_voice: str = "male",
    speech_speed: float = 0.93,
    nfe_step: int = 64,
    poll_interval: int = 15,
    max_attempts: int = 3,
    retry_interval_sec: int = 1200,
    run_timeout_sec: int = 5400,
) -> Dict[str, Path]:
    if not tasks:
        return {}

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not ref_audio_path:
        auto_ref, auto_txt = _find_repo_reference_voice()
        if auto_ref:
            ref_audio_path = auto_ref
            ref_text = auto_txt

    ref_b64 = ""
    ref_ext = ".wav"
    if ref_audio_path:
        rp = Path(ref_audio_path)
        if rp.exists() and ref_text.strip():
            print(f"🎤 [Kaggle TTS] Using Custom Reference Voice: {rp}")
            compact_bytes, ref_ext = _prepare_compact_ref_audio(rp)
            ref_b64 = base64.b64encode(compact_bytes).decode("ascii")

    script_code = _build_worker_script(
        tasks, ref_b64, ref_ext, ref_text, default_voice,
        speech_speed=speech_speed, nfe_step=nfe_step,
    )
    script_kb = len(script_code.encode("utf-8")) / 1024.0
    print(f"📦 [Kaggle TTS] Worker script payload: {script_kb:.1f} KB (Kaggle 1024 KB limit)")

    accounts = _get_kaggle_accounts()
    last_error = None

    for acc_idx, (acc_user, acc_token) in enumerate(accounts, 1):
        env_override = {"KAGGLE_USERNAME": acc_user}
        if acc_token:
            env_override["KAGGLE_API_TOKEN"] = acc_token

        _cleanup_stale_workers(acc_user, env_override=env_override)

        for attempt in range(1, max_attempts + 1):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                job_dir = tmp_path / "job"
                dl_dir = tmp_path / "out"
                job_dir.mkdir()
                dl_dir.mkdir()

                print(f"\n🚀 [Kaggle TTS | Account {acc_idx}/{len(accounts)} ({acc_user}) | Attempt {attempt}/{max_attempts}] Pushing {len(tasks)} script(s) (T4 x2 | nfe={nfe_step} | speed={speech_speed})...")
                attempt_start = time.time()
                try:
                    active_kernel_id = _push_with_fallback_slug(
                        job_dir, script_code, run_timeout_sec, acc_user, env_override=env_override
                    )
                except KaggleQuotaExceededError as qe:
                    print(f"⛔ [Kaggle Quota] {qe}")
                    last_error = qe
                    break

                running_started_at = None
                time.sleep(10)

                while True:
                    status_out = _run_kaggle(["kernels", "status", active_kernel_id], env_override=env_override).strip()
                    elapsed = int(time.time() - attempt_start)
                    print(f"⏳ [Attempt {attempt}/{max_attempts} | {elapsed}s]: {status_out}")
                    lower = status_out.lower()

                    if "complete" in lower:
                        print("📥 [Kaggle TTS] Downloading generated audio bundle...")
                        _run_kaggle(["kernels", "output", active_kernel_id, "-p", str(dl_dir)], env_override=env_override)

                        zip_path = dl_dir / "audio_bundle.zip"
                        if not zip_path.exists():
                            raise FileNotFoundError(
                                f"audio_bundle.zip পাওয়া যায়নি! ফাইলসমূহ: {[p.name for p in dl_dir.iterdir()]}"
                            )

                        result_paths: Dict[str, Path] = {}
                        with zipfile.ZipFile(zip_path, "r") as zf:
                            zf.extractall(out_dir)
                            for item in tasks:
                                fname = item["filename"]
                                result_paths[fname] = out_dir / fname

                        print(f"✅ [Kaggle TTS] All {len(tasks)} audio file(s) ready on Attempt #{attempt}!")
                        return result_paths

                    if "error" in lower or "cancel" in lower:
                        log_txt = ""
                        try:
                            _run_kaggle(["kernels", "output", active_kernel_id, "-p", str(dl_dir)], env_override=env_override)
                            log_files = list(dl_dir.glob("*.log"))
                            log_txt = log_files[0].read_text(encoding="utf-8", errors="ignore")[-1500:] if log_files else ""
                        except Exception:
                            pass
                        print(f"❌ [Attempt {attempt} Error]: {status_out}\n{log_txt}")
                        _delete_kernel_safely(active_kernel_id, env_override=env_override)
                        last_error = RuntimeError(status_out)
                        break

                    if "running" in lower:
                        if running_started_at is None:
                            running_started_at = time.time()
                            print(f"⚡ [Attempt {attempt}] GPU RUNNING শুরু হয়েছে!")
                        if time.time() - running_started_at > run_timeout_sec:
                            print(f"⏰ [Attempt {attempt}] Running timeout ({run_timeout_sec}s) পার হয়েছে।")
                            _delete_kernel_safely(active_kernel_id, env_override=env_override)
                            last_error = TimeoutError("Kaggle GPU running timeout")
                            break
                    else:
                        if time.time() - attempt_start >= retry_interval_sec:
                            print(f"⏰ [Attempt {attempt}] ২০ মিনিট ধরে QUEUED অবস্থায় আছে। বাতিল করে পরের চেষ্টা করা হচ্ছে...")
                            _delete_kernel_safely(active_kernel_id, env_override=env_override)
                            last_error = TimeoutError("Kaggle queue timeout")
                            break

                    time.sleep(poll_interval)

            if attempt < max_attempts:
                remaining_wait = int(retry_interval_sec - (time.time() - attempt_start))
                if remaining_wait > 10:
                    print(f"⏱️ পরবর্তী চেষ্টার আগে {remaining_wait} সেকেন্ড অপেক্ষা করা হচ্ছে...")
                    time.sleep(remaining_wait)

    raise RuntimeError(f"Kaggle ব্যর্থ হয়েছে ({last_error})।")
