import os
import sys
import subprocess
import shutil

# --- Auto-install required lightweight packages ---
REQUIRED_LIBS = ["fastapi", "uvicorn", "yt-dlp", "mutagen", "requests", "sse-starlette", "imageio-ffmpeg"]
missing = []
for lib in REQUIRED_LIBS:
    try:
        __import__(lib.replace("-", "_"))
    except ImportError:
        missing.append(lib)

if missing:
    print(f"[*] Installing missing dependencies: {', '.join(missing)}...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])
    print("[✓] Dependencies installed.\n")

import re
import json
import glob
import time
import base64
import asyncio
import collections
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
import yt_dlp
from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC, ID3NoHeaderError
import requests
import uvicorn

# --- Setup Directories ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STORAGE_DIR = os.path.join(BASE_DIR, "downloads")
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")
COOKIES_SOURCE_FILE = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
COOKIES_SOURCE_B64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
RUNTIME_COOKIES_FILE = os.path.join(tempfile.gettempdir(), "ume-youtube-cookies.txt")
_cookies_lock = threading.Lock()
os.makedirs(STORAGE_DIR, exist_ok=True)

# --- Ensure FFmpeg is accessible ---
def resolve_ffmpeg() -> Optional[str]:
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

FFMPEG_CMD = resolve_ffmpeg()


def get_js_runtime_options() -> dict:
    runtimes = {}
    for name in ("deno", "node", "bun", "quickjs"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return {"js_runtimes": runtimes or {"deno": {}}}


def normalize_cookie_jar(content: bytes) -> bytes:
    """Accept either a Netscape cookie jar or a browser JSON cookie export."""
    try:
        text = content.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return content
    if not text or text[0] not in "[{":
        return content
    try:
        data = json.loads(text)
    except ValueError:
        return content
    if isinstance(data, dict):
        data = data.get("cookies")
    if not isinstance(data, list):
        return content
    lines = ["# Netscape HTTP Cookie File"]
    for c in data:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        if not domain or not name:
            continue
        value = str(c.get("value") if c.get("value") is not None else "")
        include_sub = "FALSE" if c.get("hostOnly") else "TRUE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = c.get("expirationDate")
        expiry = str(int(exp)) if exp and not c.get("session") else "0"
        prefix = "#HttpOnly_" if c.get("httpOnly") else ""
        lines.append("\t".join([prefix + domain, include_sub, path, secure, expiry, name, value]))
    if len(lines) == 1:
        return content
    return ("\n".join(lines) + "\n").encode("utf-8")


def ensure_cookies_file() -> str:
    """Return a writable Netscape cookie jar.

    When YTDLP_COOKIES_FILE or YTDLP_COOKIES_B64 is set (e.g. a Render secret file),
    its contents (Netscape jar or JSON cookie export) are copied to a writable runtime
    jar so yt-dlp can refresh it. Otherwise an anonymous jar is created and yt-dlp
    fills it with visitor cookies.
    """
    if COOKIES_SOURCE_FILE or COOKIES_SOURCE_B64:
        with _cookies_lock:
            try:
                content = None
                if COOKIES_SOURCE_FILE and os.path.exists(COOKIES_SOURCE_FILE):
                    with open(COOKIES_SOURCE_FILE, "rb") as fh:
                        content = fh.read()
                elif COOKIES_SOURCE_B64:
                    content = base64.b64decode(COOKIES_SOURCE_B64)
                if content:
                    content = normalize_cookie_jar(content)
                    existing = None
                    if os.path.exists(RUNTIME_COOKIES_FILE):
                        with open(RUNTIME_COOKIES_FILE, "rb") as fh:
                            existing = fh.read()
                    if existing != content:
                        with open(RUNTIME_COOKIES_FILE, "wb") as fh:
                            fh.write(content)
                        try:
                            os.chmod(RUNTIME_COOKIES_FILE, 0o600)
                        except OSError:
                            pass
                    return RUNTIME_COOKIES_FILE
            except Exception as e:
                print(f"[Cookies] Failed to load configured cookies source: {e}")
    if not os.path.exists(COOKIES_FILE):
        try:
            with open(COOKIES_FILE, "w", encoding="utf-8") as fh:
                fh.write("# Netscape HTTP Cookie File\n")
        except OSError:
            pass
    return COOKIES_FILE

def get_ydl_options() -> dict:
    options = {'quiet': True, 'skip_download': True}
    options.update(get_js_runtime_options())
    if FFMPEG_CMD:
        options['ffmpeg_location'] = FFMPEG_CMD
    options['cookiefile'] = ensure_cookies_file()
    return options


def check_ffmpeg():
    if not FFMPEG_CMD:
        return False
    try:
        subprocess.run([FFMPEG_CMD, "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except FileNotFoundError:
        return False

# --- In-Memory Event Hub (Replaces Redis Pub/Sub) ---
class EventBus:
    def __init__(self):
        self.channels: Dict[str, List[asyncio.Queue]] = collections.defaultdict(list)
        self.last_event: Dict[str, dict] = {}

    def subscribe(self, job_id: str) -> asyncio.Queue:
        q = asyncio.Queue()
        last = self.last_event.get(job_id)
        if last is not None:
            q.put_nowait(last)
        self.channels[job_id].append(q)
        return q

    def unsubscribe(self, job_id: str, q: asyncio.Queue):
        if job_id in self.channels and q in self.channels[job_id]:
            self.channels[job_id].remove(q)
            if not self.channels[job_id]:
                del self.channels[job_id]
                self.last_event.pop(job_id, None)

    async def publish(self, job_id: str, data: dict):
        self.last_event[job_id] = data
        for q in self.channels.get(job_id, []):
            await q.put(data)

event_bus = EventBus()

# --- Metadata Tagging ---
def inject_mp3_tags(file_path: str, title: str, artist: str, artwork_url: Optional[str]):
    try:
        try:
            audio = ID3(file_path)
        except ID3NoHeaderError:
            audio = ID3()

        audio.add(TIT2(encoding=3, text=title))
        audio.add(TPE1(encoding=3, text=artist))
        audio.add(TALB(encoding=3, text=title))

        if artwork_url:
            try:
                img_data = requests.get(artwork_url, timeout=5).content
                audio.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=img_data))
            except Exception:
                pass

        audio.save(file_path, v2_version=3)
    except Exception as e:
        print(f"[Tagger Error] {e}")

# --- Stream Selection Helpers ---
def _http_headers_arg(fmt: Optional[dict]) -> Optional[str]:
    headers = (fmt or {}).get("http_headers") or {}
    arg = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    return arg or None

def _parse_height(resolution: Optional[str]) -> Optional[int]:
    m = re.search(r"(\d+)", resolution or "")
    return int(m.group(1)) if m else None


def format_resolution_label(fmt: dict) -> str:
    height = fmt.get("height")
    if height:
        return f"{height}p"
    res = str(fmt.get("resolution") or "").strip()
    m = re.search(r"(\d{3,4})p", res)
    if m:
        return m.group(0)
    format_id = str(fmt.get("format_id") or "").strip()
    if format_id:
        return format_id.upper() if len(format_id) <= 4 and format_id.isalpha() else format_id
    return "Video"


def pick_video_format(formats: List[dict], resolution: Optional[str]) -> Optional[dict]:
    videos = [f for f in formats if f.get("vcodec") != "none" and f.get("video_ext") != "none" and f.get("url")]
    target_height = _parse_height(resolution)
    if target_height:
        exact = [f for f in videos if f.get("height") == target_height]
        if exact:
            videos = exact
        else:
            videos = [f for f in videos if (f.get("height") or 0) <= target_height] or videos
    elif resolution:
        target = resolution.strip().lower()
        matched = [
            f for f in videos
            if str(f.get("format_id") or "").lower() == target
            or format_resolution_label(f).lower() == target
        ]
        if matched:
            videos = matched
    if not videos:
        return None

    def score(f):
        ext = f.get("ext") or ""
        vcodec = f.get("vcodec") or ""
        if ext == "mp4" and not vcodec.startswith(("vp9", "vp09", "vp8")):
            codec_rank = 3
        elif ext == "mp4":
            codec_rank = 2
        else:
            codec_rank = 1
        proto_rank = 1 if f.get("protocol") == "https" else 0
        return (codec_rank, f.get("height") or 0, proto_rank, f.get("tbr") or 0, f.get("fps") or 0, f.get("quality") or 0)

    return max(videos, key=score)

def pick_audio_format(formats: List[dict], prefer_aac: bool = False) -> Optional[dict]:
    audios = [
        f for f in formats
        if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none") and f.get("url")
    ]
    if not audios:
        return None

    def score(f):
        aac_rank = 1 if prefer_aac and (f.get("acodec") or "").startswith("mp4a") else 0
        proto_rank = 1 if f.get("protocol") == "https" else 0
        return (aac_rank, proto_rank, f.get("abr") or 0, f.get("tbr") or 0)

    return max(audios, key=score)

def probe_duration(path: str) -> float:
    try:
        res = subprocess.run(
            [FFMPEG_CMD, "-hide_banner", "-i", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        return 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))

class _RangeUnsupported(Exception):
    pass

class _FatalHTTPError(Exception):
    pass

def download_via_http(fmt: dict, tmp_dir: str, label: str, state: dict, on_progress, workers: int = 6) -> str:
    """Download through several parallel Range connections; googlevideo throttles each connection."""
    url = fmt.get("url")
    if not url:
        raise RuntimeError(f"No URL for {label} stream.")
    headers = dict(fmt.get("http_headers") or {})
    ext = fmt.get("ext") or "mp4"
    out_path = os.path.join(tmp_dir, f"{label}.{ext}")
    exact_size = int(fmt["filesize"]) if fmt.get("filesize") else None
    lock = threading.Lock()
    state.setdefault("downloaded", {})[label] = 0.0
    if exact_size:
        state.setdefault("totals", {})[label] = float(exact_size)

    if not exact_size or exact_size < 1024 * 1024:
        with requests.get(url, headers=headers, stream=True, timeout=(15, 25)) as r:
            if r.status_code not in (200, 206):
                raise RuntimeError(f"HTTP {r.status_code}")
            expected = exact_size
            if expected is None:
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit():
                    expected = int(cl)
                    state["totals"][label] = float(expected)
            got = 0
            with open(out_path, "wb") as fh:
                for chunk in r.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    got += len(chunk)
                    state["downloaded"][label] = float(got)
                    on_progress()
        if expected and got < expected * 0.98:
            raise RuntimeError(f"Incomplete {label} download: got {got} of {expected} bytes.")
        return out_path

    workers = max(1, min(workers, int(exact_size // (512 * 1024)) or 1))
    per = exact_size // workers
    ranges = []
    pos = 0
    for i in range(workers):
        end = exact_size - 1 if i == workers - 1 else pos + per - 1
        ranges.append((i, pos, end))
        pos = end + 1
    got_by = [0] * workers

    def fetch_range(idx, start, end):
        part_path = f"{out_path}.part{idx}"
        attempts = 0
        while True:
            have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            if have >= end - start + 1:
                return part_path
            req_headers = dict(headers)
            req_headers["Range"] = f"bytes={start + have}-{end}"
            try:
                with requests.get(url, headers=req_headers, stream=True, timeout=(15, 25)) as r:
                    if r.status_code == 200:
                        raise _RangeUnsupported()
                    if r.status_code != 206:
                        if r.status_code in (403, 404, 410):
                            raise _FatalHTTPError(f"HTTP {r.status_code}")
                        raise RuntimeError(f"HTTP {r.status_code}")
                    with open(part_path, "ab" if have else "wb") as fh:
                        for chunk in r.iter_content(256 * 1024):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            have += len(chunk)
                            with lock:
                                got_by[idx] = have
                                state["downloaded"][label] = float(sum(got_by))
                            on_progress()
                            if have >= end - start + 1:
                                break
                if have >= end - start + 1:
                    return part_path
                raise RuntimeError(f"Short read ({have}/{end - start + 1} bytes)")
            except (_RangeUnsupported, _FatalHTTPError):
                raise
            except Exception as e:
                attempts += 1
                if attempts >= 4:
                    raise RuntimeError(f"{label} range {idx} failed: {e}")
                time.sleep(1.5 * attempts)

    parts = []
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(fetch_range, idx, start, end) for idx, start, end in ranges]
            for fut in futures:
                parts.append(fut.result())
        with open(out_path, "wb") as out:
            for part in sorted(parts):
                with open(part, "rb") as pf:
                    shutil.copyfileobj(pf, out, 1024 * 1024)
    finally:
        for p in glob.glob(out_path + ".part*"):
            try:
                os.remove(p)
            except OSError:
                pass
    final = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    if final != exact_size:
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise RuntimeError(f"Incomplete {label} download: got {final} of {exact_size} bytes.")
    return out_path


# --- Background Task Worker (Replaces Celery) ---
def download_stream(url: str, fmt: dict, tmp_dir: str, label: str, state: dict, on_progress) -> str:
    result = {"path": None}

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                state["totals"][label] = float(total)
            state["downloaded"][label] = float(d.get("downloaded_bytes") or 0)
            on_progress()
        elif d.get("status") == "finished":
            done = float(d.get("total_bytes") or d.get("downloaded_bytes") or 0)
            state["downloaded"][label] = done
            result["path"] = d.get("filename")
            on_progress()

    options = get_ydl_options()
    options.update({
        "skip_download": False,
        "format": fmt["format_id"],
        "outtmpl": os.path.join(tmp_dir, f"{label}.%(ext)s"),
        "noplaylist": True,
        "noprogress": True,
        "concurrent_fragment_downloads": 8,
        "overwrites": True,
        "progress_hooks": [hook],
    })
    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])

    path = result["path"]
    if not path or not os.path.exists(path):
        candidates = [c for c in sorted(glob.glob(os.path.join(tmp_dir, f"{label}.*"))) if not c.endswith(".part")]
        if not candidates:
            raise RuntimeError(f"Download failed for {label} stream.")
        path = candidates[0]
    expected = fmt.get("filesize")
    actual = os.path.getsize(path)
    if expected and actual < float(expected) * 0.98:
        raise RuntimeError(f"Incomplete {label} download: got {actual} of {expected} bytes.")
    return path


def select_job_formats(info: dict, target_format: str, resolution: Optional[str]):
    formats = info.get("formats", []) or []
    if target_format in ("mp3", "m4a", "wav"):
        audio_fmt = pick_audio_format(formats, prefer_aac=(target_format == "m4a"))
        if audio_fmt:
            return None, audio_fmt
        # Some clients (e.g. web_embedded HLS) only offer muxed video+audio
        muxed = [
            f for f in formats
            if f.get("url") and f.get("vcodec") != "none" and f.get("video_ext") != "none" and f.get("acodec") != "none"
        ]
        if not muxed:
            raise RuntimeError("No downloadable audio stream found.")
        return min(muxed, key=lambda f: (f.get("height") or 10**6, f.get("tbr") or 10**6)), None
    video_fmt = pick_video_format(formats, resolution)
    if not video_fmt:
        raise RuntimeError(f"No video stream available for {resolution or 'requested quality'}.")
    has_audio = video_fmt.get("acodec") != "none"
    audio_fmt = None if has_audio else pick_audio_format(formats, prefer_aac=True)
    return video_fmt, audio_fmt


def _run_job_attempt(job_id: str, payload: dict, loop: asyncio.AbstractEventLoop, notify, info: dict):
    output_path = None
    tmp_dir = None
    try:
        url = payload["url"]
        target_format = payload["target_format"]
        resolution = payload.get("resolution")
        trim = payload.get("trim", {})
        start_time = trim.get("start") if trim.get("enabled") else None
        end_time = trim.get("end") if trim.get("enabled") else None
        duration = float(info.get("duration") or 0)
        video_fmt, audio_fmt = select_job_formats(info, target_format, resolution)

        output_file = f"{job_id}.{target_format}"
        output_path = os.path.join(STORAGE_DIR, output_file)

        use_local = all(
            (f or {}).get("protocol", "https") in ("http", "https")
            for f in (video_fmt, audio_fmt)
        )
        direct_mode = not use_local
        video_input = audio_input = None
        if use_local:
            try:
                tmp_dir = tempfile.mkdtemp(prefix=f"ume_{job_id}_")
                state = {"totals": {}, "downloaded": {}}
                for label, fmt in (("video", video_fmt), ("audio", audio_fmt)):
                    if fmt:
                        est = fmt.get("filesize") or fmt.get("filesize_approx")
                        if est:
                            state["totals"][label] = float(est)
                last_pct = {"p": -1}

                def on_download_progress():
                    totals, downloaded = state["totals"], state["downloaded"]
                    keys = set(totals) | set(downloaded)
                    total_sum = sum(max(totals.get(k, 0.0), downloaded.get(k, 0.0)) for k in keys)
                    done_sum = sum(min(downloaded.get(k, 0.0), totals.get(k, downloaded.get(k, 0.0))) for k in keys)
                    if total_sum > 0:
                        p = 20 + int(min(1.0, done_sum / total_sum) * 65)
                        if p != last_pct["p"]:
                            last_pct["p"] = p
                            notify("DOWNLOADING", p)

                def fetch_stream(fmt, label):
                    try:
                        return download_via_http(fmt, tmp_dir, label, state, on_download_progress)
                    except Exception as http_err:
                        print(f"[Job {job_id}] Parallel HTTP download failed for {label} stream ({http_err}); trying yt-dlp downloader.")
                        for leftover in glob.glob(os.path.join(tmp_dir, f"{label}.*")):
                            try:
                                os.remove(leftover)
                            except OSError:
                                pass
                        state["downloaded"][label] = 0.0
                        return download_stream(url, fmt, tmp_dir, label, state, on_download_progress)

                notify("DOWNLOADING", 20)
                if video_fmt:
                    video_input = fetch_stream(video_fmt, "video")
                if audio_fmt:
                    audio_input = fetch_stream(audio_fmt, "audio")
                notify("DOWNLOADING", 85)
            except Exception as dl_err:
                print(f"[Job {job_id}] Stream download failed ({dl_err}); falling back to direct ffmpeg streaming.")
                if tmp_dir:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    tmp_dir = None
                video_input = audio_input = None
                direct_mode = True

        cmd = [FFMPEG_CMD, "-y", "-nostats", "-loglevel", "warning", "-progress", "pipe:1"]
        if start_time:
            cmd.extend(["-ss", start_time])
        if end_time:
            cmd.extend(["-to", end_time])

        if video_fmt:
            if video_input:
                cmd.extend(["-i", video_input])
            else:
                headers = _http_headers_arg(video_fmt)
                if headers:
                    cmd.extend(["-headers", headers])
                cmd.extend(["-i", video_fmt["url"]])
        if audio_fmt:
            if audio_input:
                cmd.extend(["-i", audio_input])
            else:
                headers = _http_headers_arg(audio_fmt)
                if headers:
                    cmd.extend(["-headers", headers])
                cmd.extend(["-i", audio_fmt["url"]])

        audio_source_codec = ((audio_fmt or video_fmt) or {}).get("acodec") or ""
        audio_copy = audio_source_codec.startswith("mp4a")

        if target_format == "mp3":
            cmd.extend(["-vn", "-codec:a", "libmp3lame", "-b:a", payload.get("bitrate", "320k"), "-ar", "44100"])
        elif target_format == "m4a":
            if audio_copy:
                cmd.extend(["-vn", "-c:a", "copy"])
            else:
                cmd.extend(["-vn", "-c:a", "aac", "-b:a", payload.get("bitrate", "192k")])
        elif target_format == "wav":
            cmd.extend(["-vn", "-acodec", "pcm_s16le", "-ar", "44100"])
        elif target_format == "mp4":
            cmd.extend(["-c:v", "copy"])
            if audio_copy:
                cmd.extend(["-c:a", "copy"])
            else:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            cmd.extend(["-movflags", "+faststart"])
            vcodec = (video_fmt or {}).get("vcodec") or ""
            vext = (video_fmt or {}).get("ext") or ""
            if vext != "mp4" or vcodec.startswith(("vp9", "vp09", "vp8")):
                cmd.extend(["-strict", "-2"])

        cmd.append(output_path)

        proc_start = 20 if direct_mode else 85
        proc_span = 70 if direct_mode else 12
        proc_cap = 90 if direct_mode else 97
        notify("PROCESSING", proc_start)
        # stderr must not be a pipe: an undrained pipe buffer can block ffmpeg indefinitely
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errlog:
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errlog, universal_newlines=True)

            time_regex = re.compile(r"out_time_ms=(\d+)")
            last_ffmpeg_pct = -1
            for line in process.stdout:
                m = time_regex.search(line)
                if m and duration > 0:
                    elapsed_s = int(m.group(1)) / 1_000_000.0
                    p = min(proc_cap, proc_start + int((elapsed_s / duration) * proc_span))
                    if p != last_ffmpeg_pct:
                        last_ffmpeg_pct = p
                        notify("PROCESSING", p)

            process.wait()
            errlog.seek(0)
            stderr_output = errlog.read()[-4000:]

        if process.returncode != 0 or not os.path.exists(output_path):
            if output_path and os.path.exists(output_path):
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            tail = " ".join((stderr_output or "").strip().splitlines()[-4:])[-400:]
            raise RuntimeError(f"FFmpeg failed: {tail or 'unknown error'}")

        # ffmpeg exits 0 when a remote stream closes early, yielding a silently truncated file
        if not start_time and not end_time and duration > 5:
            actual_duration = probe_duration(output_path)
            if 0 < actual_duration < duration * 0.97 and (duration - actual_duration) > 2:
                try:
                    os.remove(output_path)
                except OSError:
                    pass
                raise RuntimeError(
                    f"Incomplete media: only {int(actual_duration)}s of {int(duration)}s was received (stream was cut off). Please try again."
                )

        if target_format == "mp3":
            notify("TAGGING_METADATA", 98)
            inject_mp3_tags(output_path, payload.get("title", "Media"), payload.get("artist", "Artist"), payload.get("thumbnail"))

        safe_name = re.sub(r'[\\/*?:"<>|]', "", payload.get("title", "download"))
        dl_url = f"/api/v1/download/{output_file}?name={safe_name}.{target_format}"
        notify("COMPLETE", 100, download_url=dl_url)
    except Exception:
        if output_path and os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        raise
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


CLIENT_FALLBACKS = [None, "web_embedded", "mweb", "tv_simply", "android_vr"]


def execute_ffmpeg_job(job_id: str, payload: dict, loop: asyncio.AbstractEventLoop):
    def notify(stage: str, percent: int, download_url: Optional[str] = None, error: Optional[str] = None):
        msg = {"stage": stage, "percent": percent}
        if download_url:
            msg["download_url"] = download_url
        if error:
            msg["error"] = error
        asyncio.run_coroutine_threadsafe(event_bus.publish(job_id, msg), loop)

    try:
        if not FFMPEG_CMD:
            raise RuntimeError("FFmpeg not found. Install it with: winget install Gyan.FFmpeg")
        notify("INITIALIZING", 5)
        url = payload["url"]
        clients = CLIENT_FALLBACKS if "youtu" in url.lower() else [None]
        last_error = None
        for idx, client in enumerate(clients):
            try:
                notify("RESOLVING_STREAMS", 10)
                options = get_ydl_options()
                if client:
                    options["extractor_args"] = {"youtube": {"player_client": [client]}}
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
                _run_job_attempt(job_id, payload, loop, notify, info)
                return
            except Exception as e:
                last_error = e
                print(f"[Job {job_id}] Attempt {idx + 1}/{len(clients)} ({client or 'default'}) failed: {e}")
                if idx + 1 < len(clients):
                    time.sleep(0.5)
        raise last_error if last_error else RuntimeError("Job failed.")
    except Exception as e:
        print(f"[Job {job_id} Failed] {e}")
        notify("FAILED", 0, error=str(e))

# --- FastAPI App ---
app = FastAPI()

ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

class ExtractReq(BaseModel):
    url: str

class TrimOptions(BaseModel):
    enabled: bool = False
    start: Optional[str] = None
    end: Optional[str] = None

class JobReq(BaseModel):
    url: str
    target_format: str
    bitrate: str = "320k"
    resolution: Optional[str] = None
    title: str = "Media"
    artist: str = "Artist"
    thumbnail: Optional[str] = None
    trim: TrimOptions = TrimOptions()

def extract_for_client(url: str, client: Optional[str]) -> dict:
    options = get_ydl_options()
    if client:
        options["extractor_args"] = {"youtube": {"player_client": [client]}}
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(url, download=False)


def extract_with_fallback(url: str) -> dict:
    clients = CLIENT_FALLBACKS if "youtu" in url.lower() else [None]
    last_error = None
    for client in clients:
        try:
            return extract_for_client(url, client)
        except Exception as e:
            last_error = e
            print(f"[Extract] ({client or 'default'}) failed: {e}")
    raise last_error if last_error else RuntimeError("Extraction failed.")


def direct_video_options(info: dict) -> List[dict]:
    options = []
    seen = set()
    for f in info.get("formats", []) or []:
        if (
            f.get("url")
            and f.get("protocol") in ("http", "https")
            and f.get("vcodec") != "none"
            and f.get("video_ext") != "none"
            and f.get("acodec") != "none"
            and f.get("ext") == "mp4"
        ):
            resolution = format_resolution_label(f)
            if resolution in seen:
                continue
            seen.add(resolution)
            options.append({
                "resolution": resolution,
                "format_id": f.get("format_id"),
                "ext": "mp4",
                "direct_url": f.get("url"),
                "http_headers": f.get("http_headers") or {},
            })
    options.sort(key=lambda o: int(re.search(r"(\d+)", o["resolution"]).group(1)) if re.search(r"(\d+)p$", o["resolution"]) else 0)
    return options


def url_is_streamable(url: str, headers: Optional[dict] = None) -> bool:
    try:
        req_headers = dict(headers or {})
        req_headers["Range"] = "bytes=0-1023"
        r = requests.get(url, headers=req_headers, timeout=15, stream=True)
        ok = r.status_code in (200, 206)
        r.close()
        return ok
    except Exception:
        return False


def working_direct_options(info: dict) -> List[dict]:
    working = []
    for o in direct_video_options(info):
        if url_is_streamable(o["direct_url"], o.get("http_headers")):
            working.append({k: v for k, v in o.items() if k != "http_headers"})
    return working


def muxed_video_options(url: str, formats: List[dict]) -> List[dict]:
    if "youtu" in url.lower():
        dash_res = ["1080p", "2160p"]
        return [{"resolution": r} for r in dash_res if any(f.get("resolution") == r or str(f.get("height")) in r for f in formats)]
    options = []
    seen = set()
    for f in formats:
        if f.get("url") and f.get("vcodec") != "none" and f.get("video_ext") != "none" and f.get("acodec") != "none":
            resolution = format_resolution_label(f)
            if resolution in seen:
                continue
            seen.add(resolution)
            options.append({"resolution": resolution})
    options.sort(key=lambda o: int(re.search(r"(\d+)", o["resolution"]).group(1)) if re.search(r"(\d+)p$", o["resolution"]) else 0)
    return options


@app.post("/api/v1/extract")
def extract(req: ExtractReq):
    try:
        data = extract_with_fallback(req.url)
        formats = data.get("formats", []) or []

        direct_video = working_direct_options(data)
        if not direct_video and "youtu" in req.url.lower():
            for _ in range(2):
                for client in ("web_embedded", "mweb", "tv_simply"):
                    try:
                        alt = extract_for_client(req.url, client)
                    except Exception:
                        continue
                    direct_video = working_direct_options(alt)
                    if direct_video:
                        break
                if direct_video:
                    break

        muxed_video = muxed_video_options(req.url, formats)

        preview_audio = next((f["url"] for f in reversed(formats) if f.get("vcodec") == "none" and f.get("acodec") != "none" and f.get("url")), None)

        return {
            "title": data.get("title"),
            "uploader": data.get("uploader"),
            "duration": data.get("duration"),
            "thumbnail": data.get("thumbnail"),
            "preview_audio_url": preview_audio,
            "preview_video_url": direct_video[0]["direct_url"] if direct_video else None,
            "direct_video": direct_video,
            "muxed_video": muxed_video
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/v1/diag")
def diag(clients: Optional[str] = None, url: str = "https://www.youtube.com/watch?v=jNQXAC9IVRw"):
    jar = ensure_cookies_file()
    info = {
        "yt_dlp": yt_dlp.version.__version__,
        "cookies_env_file": bool(COOKIES_SOURCE_FILE),
        "cookies_env_b64": bool(COOKIES_SOURCE_B64),
        "source_file_exists": bool(COOKIES_SOURCE_FILE and os.path.exists(COOKIES_SOURCE_FILE)),
        "source_size": os.path.getsize(COOKIES_SOURCE_FILE) if COOKIES_SOURCE_FILE and os.path.exists(COOKIES_SOURCE_FILE) else 0,
        "runtime_path": jar,
        "runtime_size": os.path.getsize(jar) if os.path.exists(jar) else 0,
    }
    try:
        with open(jar, encoding="utf-8", errors="ignore") as fh:
            lines = [l for l in fh if l.strip() and (not l.startswith("#") or l.startswith("#HttpOnly_"))]
        names = {l.rstrip("\n").split("\t")[5] for l in lines if "\t" in l}
        info["cookie_count"] = len(lines)
        info["has_login_info"] = "LOGIN_INFO" in names
        info["has_secure_1psid"] = "__Secure-1PSID" in names
        info["has_secure_ynid"] = "__Secure-YNID" in names
    except Exception as e:
        info["cookie_parse_error"] = str(e)
    if clients:
        try:
            opts = get_ydl_options()
            opts["extractor_args"] = {"youtube": {"player_client": [c.strip() for c in clients.split(",") if c.strip()]}}
            with yt_dlp.YoutubeDL(opts) as ydl:
                data = ydl.extract_info(url, download=False)
            info["probe"] = {"clients": clients, "ok": True, "title": data.get("title"), "n_formats": len(data.get("formats") or [])}
        except Exception as e:
            info["probe"] = {"clients": clients, "ok": False, "error": str(e)[:300]}
    return info

@app.post("/api/v1/jobs")
async def create_job(payload: JobReq):
    import uuid
    job_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, execute_ffmpeg_job, job_id, payload.model_dump(), loop)
    return {"job_id": job_id}

@app.get("/api/v1/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request):
    async def sse():
        q = event_bus.subscribe(job_id)
        try:
            while True:
                if await request.is_disconnected():
                    break
                data = await q.get()
                yield {"event": "progress", "data": json.dumps(data)}
                if data.get("stage") in ("COMPLETE", "FAILED"):
                    break
        finally:
            event_bus.unsubscribe(job_id, q)
    return EventSourceResponse(sse())

@app.get("/api/v1/download/{filename}")
async def download(filename: str, name: str = Query("media")):
    path = os.path.join(STORAGE_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="File expired or missing.")
    return FileResponse(path, filename=name, media_type="application/octet-stream")

if os.path.exists(FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")

if __name__ == "__main__":
    if not check_ffmpeg():
        print("\n" + "="*70)
        print("⚠️  CRITICAL: FFmpeg was not detected on your system!")
        print("Install it with: pip install imageio-ffmpeg")
        print("or on PowerShell: winget install Gyan.FFmpeg")
        print("="*70 + "\n")
    
    print("\n🚀 Universal Media Extractor is live!")
    print("👉 Open your browser to: http://localhost:8000\n")
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)