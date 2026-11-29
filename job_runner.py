"""
job_runner.py
─────────────
Runs the full pipeline for one reel_data.json job:
  1. Download the YouTube video
  2. Cut clips
  3. Render 9:16 reels
  4. Schedule each reel upload at its configured datetime

Designed for a 1 OCPU / 1 GB RAM server:
  - Only ONE job runs at a time (enforced by the caller via a threading.Lock).
  - ffmpeg clip cutting already uses a single thread when re-encoding.
  - reel rendering uses os.cpu_count() threads internally (also 1 on this server).
  - After rendering, upload scheduling is handed off to lightweight APScheduler
    jobs so the render thread is freed immediately.

Usage (called from bot.py):
    runner = JobRunner(job_data, job_id, status_callback)
    runner.start()   # non-blocking; runs in a daemon thread
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger

import downloader
import Video_Clipper
import reel_maker_SUB
from Uploader import YouTubeUploader

# ── directories ────────────────────────────────────────────────────────────────
DOWNLOADS_DIR    = "downloads"
CREDENTIALS_DIR  = "credentials"
COOKIES_DIR      = "cookies"

# A single shared APScheduler instance for all deferred uploads.
# Started once when this module is imported.
_scheduler = BackgroundScheduler(timezone="UTC")
_scheduler.start()


# ══════════════════════════════════════════════════════════════════════════════
class JobRunner:
    """
    Encapsulates one pipeline run.

    Args:
        job_data         : Parsed dict from reel_data.json.
        job_id           : Unique string identifier (used for isolated dirs).
        status_callback  : Callable[[str], None] — called with status text at
                           each pipeline stage. The bot uses this to send
                           Telegram messages.
    """

    def __init__(
        self,
        job_data: Dict[str, Any],
        job_id: str,
        status_callback: Callable[[str], None],
    ):
        self.data     = job_data
        self.job_id   = job_id
        self.cb       = status_callback
        self._thread  = None

        # Per-job isolated working directories so concurrent jobs never mix files.
        self.downloads_dir = str(Path(DOWNLOADS_DIR) / job_id)
        self.clips_dir     = str(Path("clips_out")   / job_id)
        self.reels_dir     = str(Path("reels_out")   / job_id)

    # ── public API ─────────────────────────────────────────────────────────────
    def start(self):
        """Spin up a daemon thread and return immediately."""
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"job-{self.job_id}")
        self._thread.start()

    # ── pipeline ───────────────────────────────────────────────────────────────
    def _run(self):
        try:
            self._validate()
            # Skip download if a local video path was injected by the bot.
            if self.data.get("local_video"):
                filepath = self.data["local_video"]
                self.cb(f"📂 *Step 1/3* — Using uploaded video: `{Path(filepath).name}`")
            else:
                filepath = self._step_download()
            reel_paths = self._step_clip_and_render(filepath)
            self._step_schedule_uploads(reel_paths)
        except Exception as exc:
            self.cb(f"❌ Job failed: {exc}")
        finally:
            self._cleanup_working_dirs()

    def _validate(self):
        """Fail fast on bad JSON before touching ffmpeg."""
        d = self.data
        # 'url' is optional when a local video is provided.
        required = ["token", "starts", "ends", "template", "Title", "schedule"]
        if not d.get("local_video"):
            required.append("url")
        missing = [k for k in required if k not in d]
        if missing:
            raise ValueError(f"Missing required fields: {', '.join(missing)}")

        n = len(d["starts"])
        for field in ("ends", "template", "Title", "schedule"):
            if len(d[field]) != n:
                raise ValueError(
                    f"'{field}' length ({len(d[field])}) must match "
                    f"'starts' length ({n})."
                )

        token_path = Path(CREDENTIALS_DIR) / d["token"]
        if not token_path.is_file():
            raise FileNotFoundError(
                f"Token file not found: {token_path}\n"
                f"Place your OAuth token at credentials/{d['token']}"
            )

        # Validate schedules are parseable (don't check future yet — download
        # takes time, so we just parse here and let the uploader validate later).
        for i, s in enumerate(d["schedule"]):
            try:
                datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(
                    f"schedule[{i}] is not a valid ISO-8601 datetime: {s!r}"
                )

    def _step_download(self) -> str:
        self.cb("⬇️ *Step 1/3* — Downloading video…")

        # Resolve optional cookies file (relative to COOKIES_DIR).
        cookies_file = None
        raw_cookies = self.data.get("cookies")
        if raw_cookies:
            cookies_file = str(Path(COOKIES_DIR) / raw_cookies)

        dl = downloader.YouTubeDownloader()
        filepath = dl.download(self.data["url"], self.downloads_dir, cookies_file=cookies_file)
        self.cb(f"✅ Download complete: `{Path(filepath).name}`")
        return filepath

    def _step_clip_and_render(self, filepath: str):
        d = self.data
        n = len(d["starts"])

        # ── 2a. Cut clips ──────────────────────────────────────────────────────
        self.cb(f"✂️ *Step 2/3* — Cutting {n} clip(s)…")
        Video_Clipper.extract_clips(
            filepath,
            d["starts"],
            d["ends"],
            output_dir=self.clips_dir,
            mode="fast",
        )
        self.cb("✅ Clips ready.")

        # Write a temporary JSON that reel_maker_SUB can read.
        # It only needs "Title"; we pass description/tags to upload separately.
        tmp_json = Path(self.clips_dir) / "_titles.json"
        tmp_json.write_text(
            json.dumps({"Title": d["Title"]}, ensure_ascii=False),
            encoding="utf-8",
        )

        # ── 2b. Render reels ───────────────────────────────────────────────────
        self.cb(f"🎬 *Step 3/3* — Rendering {n} reel(s)… (this takes a while)")
        # threads=1 — keep RAM usage under 1 GB on VM.Standard.E2.1.Micro.
        reel_maker_SUB.make_reels(
            clips_dir  = self.clips_dir,
            json_path  = str(tmp_json),
            output_dir = self.reels_dir,
            template   = d["template"],
            watermark  = d.get("watermark"),
            blur       = d.get("blur", 40),
            title_tilt = d.get("title_tilt", 2),
            threads    = 1,
        )
        self.cb("✅ All reels rendered.")

        # Collect output paths in sorted order (reel_1.mp4, reel_2.mp4, …)
        reel_paths = sorted(
            Path(self.reels_dir).glob("reel_*.mp4"),
            key=lambda p: int(p.stem.split("_")[1]),
        )
        if not reel_paths:
            raise RuntimeError("Rendering produced no output files.")

        return reel_paths

    def _step_schedule_uploads(self, reel_paths):
        d        = self.data
        token    = str(Path(CREDENTIALS_DIR) / d["token"])
        schedule = d["schedule"]
        titles   = d["Title"]
        descs    = d.get("description", [""] * len(titles))
        tags_all = d.get("tags", [None] * len(titles))

        # Pad shorter lists so indexing never raises.
        def _pad(lst, n, default):
            return list(lst) + [default] * max(0, n - len(lst))

        n     = len(reel_paths)
        descs    = _pad(descs, n, "")
        tags_all = _pad(tags_all, n, None)

        self.cb(f"📅 Scheduling {n} upload(s)…")

        # Counter so the last upload task to finish can delete the reels folder.
        _remaining = threading.Lock()
        _pending   = [n]  # mutable int inside a list (closure-friendly)

        for i, reel_path in enumerate(reel_paths):
            reel_num  = i + 1
            sched_str = schedule[i]
            dt        = datetime.fromisoformat(
                            sched_str.replace("Z", "+00:00")
                        ).astimezone(timezone.utc)

            # Capture loop variables for the closure.
            _reel_path = str(reel_path)
            _title     = titles[i]
            _desc      = descs[i]
            _tags      = tags_all[i]
            _sched_str = sched_str
            _reel_num  = reel_num
            _token     = token

            def _upload_task(
                reel_path=_reel_path,
                title=_title,
                desc=_desc,
                tags=_tags,
                sched_str=_sched_str,
                reel_num=_reel_num,
                token=_token,
            ):
                try:
                    self.cb(
                        f"📤 Uploading reel {reel_num}: *{title}*"
                    )
                    uploader = YouTubeUploader(token_file=token)
                    result   = uploader.upload_video(
                        video_path      = reel_path,
                        title           = title,
                        description     = desc,
                        tags            = tags or [],
                        privacy_status  = "private",
                        publish_at      = sched_str,
                        notify_subscribers = True,
                    )
                    self.cb(
                        f"✅ Reel {reel_num} uploaded!\n"
                        f"🔗 {result['url']}\n"
                        f"🕐 Scheduled: `{sched_str}`"
                    )
                except Exception as exc:
                    self.cb(f"❌ Reel {reel_num} upload failed: {exc}")
                finally:
                    # Decrement counter; last task cleans up the reels folder.
                    with _remaining:
                        _pending[0] -= 1
                        if _pending[0] == 0:
                            self._cleanup_reels_dir()

            _scheduler.add_job(
                _upload_task,
                trigger=DateTrigger(run_date=dt),
                id=f"{self.job_id}_reel_{reel_num}",
                replace_existing=True,
            )

            self.cb(
                f"  📌 Reel {reel_num} — scheduled for `{sched_str}`"
            )

        self.cb(
            "🏁 Pipeline complete! Uploads are scheduled.\n"
            "The bot will notify you when each one goes live."
        )

    # ── cleanup ────────────────────────────────────────────────────────────────
    def _cleanup_working_dirs(self):
        """Remove downloads and clips dirs right after rendering to free space.
        Also remove the uploaded video file if one was used."""
        for d in (self.downloads_dir, self.clips_dir):
            shutil.rmtree(d, ignore_errors=True)
        local_video = self.data.get("local_video")
        if local_video:
            try:
                Path(local_video).unlink(missing_ok=True)
            except Exception:
                pass

    def _cleanup_reels_dir(self):
        """Remove the reels folder once every upload task has fired."""
        shutil.rmtree(self.reels_dir, ignore_errors=True)
        self.cb(f"🗑️ Cleaned up local reel files for job `{self.job_id}`.")


# ── convenience helper used by bot.py ─────────────────────────────────────────
def load_job_data(json_path: str) -> Dict[str, Any]:
    """Parse and return the reel_data.json dict."""
    with open(json_path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def new_job_id() -> str:
    """Short unique ID for a job, e.g. 'a3f2b1'."""
    return uuid.uuid4().hex[:8]
