import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional, Union

TimeVal = Union[int, float, str]

COPYABLE_VIDEO = {"h264", "hevc"}
COPYABLE_AUDIO = {"aac", "mp3", "ac3"}


def _find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # bundled with MoviePy
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        raise RuntimeError("ffmpeg not found. Install it or `pip install imageio-ffmpeg`.")


class ClipExtractor:
    """
    Extract multiple clips from one video and always write MP4.

    mode="fast"     -> copies streams MP4 supports (no re-encode), re-encodes only
                       incompatible ones (e.g. Opus audio -> AAC). Video cuts snap to
                       the previous keyframe, so they can be off by a second or two.
    mode="accurate" -> re-encodes video + audio (frame-accurate cuts).
    """

    def __init__(self, video_path: str, output_dir: str, mode: str = "fast",
                 pad_zeros: int = 0, crf: int = 18, audio_bitrate: str = "192k",
                 preset: str = "veryfast"):
        if mode not in ("fast", "accurate"):
            raise ValueError("mode must be 'fast' or 'accurate'")
        if not 0 <= crf <= 51:
            raise ValueError("crf must be between 0 (lossless) and 51")
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Video not found: {video_path}")

        self.video_path = video_path
        self.output_dir = output_dir
        self.mode = mode
        self.pad_zeros = pad_zeros
        self.crf = crf
        self.audio_bitrate = audio_bitrate
        self.preset = preset
        self.ffmpeg = _find_ffmpeg()

        os.makedirs(output_dir, exist_ok=True)
        self.duration, self.vcodec, self.acodec = self._probe()

        # Decide per-stream whether we can copy or must encode
        if mode == "fast":
            self.copy_video = self.vcodec in COPYABLE_VIDEO
            self.copy_audio = self.acodec is None or self.acodec in COPYABLE_AUDIO
        else:
            self.copy_video = self.copy_audio = False

    # ---------- helpers ----------
    def _probe(self):
        r = subprocess.run([self.ffmpeg, "-hide_banner", "-i", self.video_path],
                           capture_output=True, text=True, errors="replace")
        info = r.stderr
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
        if not m:
            raise RuntimeError("Could not read video duration")
        h, mi, s = m.groups()
        duration = int(h) * 3600 + int(mi) * 60 + float(s)

        vcodec = next((c for c in re.findall(r"Video:\s*(\w+)", info)
                       if c not in ("mjpeg", "png")), None)
        m = re.search(r"Audio:\s*(\w+)", info)
        acodec = m.group(1) if m else None
        return duration, vcodec, acodec

    @staticmethod
    def _to_seconds(t: TimeVal) -> float:
        """Accepts seconds (int/float/'12.5') or 'MM:SS' / 'HH:MM:SS'."""
        if isinstance(t, (int, float)):
            return float(t)
        parts = str(t).strip().split(":")
        if not 1 <= len(parts) <= 3:
            raise ValueError(f"Invalid time format: {t!r}")
        seconds = 0.0
        for p in parts:
            seconds = seconds * 60 + float(p)
        return seconds

    def _out_path(self, index: int) -> str:
        name = str(index).zfill(self.pad_zeros) if self.pad_zeros else str(index)
        return os.path.join(self.output_dir, f"{name}.mp4")  # always MP4

    def _build_cmd(self, s: float, e: float, out: str) -> List[str]:
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-ss", f"{s:.3f}", "-i", self.video_path, "-t", f"{e - s:.3f}",
               "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
        if self.copy_video:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", "libx264", "-preset", self.preset,
                    "-crf", str(self.crf), "-pix_fmt", "yuv420p"]
        if self.copy_audio:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", self.audio_bitrate]
        cmd += ["-avoid_negative_ts", "make_zero", "-movflags", "+faststart", out]
        return cmd

    def _run_job(self, job):
        i, s, e = job
        out = self._out_path(i)
        r = subprocess.run(self._build_cmd(s, e, out), capture_output=True,
                           text=True, errors="replace")
        if r.returncode != 0:
            if os.path.exists(out):
                os.remove(out)  # don't leave a corrupt partial file
            print(f"[clip {i}] failed: {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'unknown error'}")
            return i, None
        print(f"[clip {i}] saved -> {out}")
        return i, out

    # ---------- main ----------
    def extract(self, starts: List[TimeVal], ends: List[TimeVal]) -> List[Optional[str]]:
        """Returns output paths in order (None for clips that failed or were skipped)."""
        if len(starts) != len(ends):
            raise ValueError("starts and ends must have the same length")

        jobs = []
        for i, (s, e) in enumerate(zip(starts, ends), start=1):
            try:
                s, e = self._to_seconds(s), self._to_seconds(e)
                if s < 0:
                    raise ValueError("start time is negative")
                if s >= self.duration:
                    raise ValueError(f"start ({s}s) is beyond video duration ({self.duration:.2f}s)")
                e = min(e, self.duration)
                if e <= s:
                    raise ValueError("end time must be greater than start time")
                jobs.append((i, s, e))
            except Exception as err:
                print(f"[clip {i}] skipped: {err}")

        results: List[Optional[str]] = [None] * len(starts)

        # Pure stream-copy is I/O bound -> run in parallel.
        # Encoding already uses all CPU cores inside ffmpeg -> run one at a time.
        workers = min(4, os.cpu_count() or 2) if (self.copy_video and self.copy_audio) else 1
        if workers > 1 and len(jobs) > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for i, out in pool.map(self._run_job, jobs):
                    results[i - 1] = out
        else:
            for job in jobs:
                i, out = self._run_job(job)
                results[i - 1] = out

        return results


# ---------- function wrapper ----------
def extract_clips(video_path, starts, ends, output_dir, mode="fast",
                  pad_zeros=0, crf=18, audio_bitrate="192k", preset="veryfast"):
    return ClipExtractor(video_path, output_dir, mode, pad_zeros,
                         crf, audio_bitrate, preset).extract(starts, ends)


# ---------- example ----------
if __name__ == "__main__":
    extract_clips(
        video_path="3rdc.mkv",
        starts=[50, 50,50,50,50,50],
        ends=[100, 100,100,100,100,100],
        output_dir="clips_out",
        mode="fast",       # use "accurate" for frame-exact cuts
    )
    # Output: clips_out/1.mp4, clips_out/2.mp4