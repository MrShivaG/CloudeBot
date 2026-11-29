
import os
import shutil
from pathlib import Path
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError


class YouTubeDownloader:

    def __init__(self):
        self.ffmpeg = shutil.which("ffmpeg")
        if not self.ffmpeg:
            raise RuntimeError(
                "FFmpeg not found. Install it and ensure it is on PATH.\n"
                "  Oracle Linux / RHEL:  sudo dnf install ffmpeg  "
                "(enable RPM Fusion first)\n"
                "  or:  sudo dnf install ffmpeg-free  (Fedora EPEL/CRB)"
            )

    def download(self, url: str, output_dir: str, cookies_file: str = None) -> str:
        """
        Download a YouTube video in the highest available quality.

        Args:
            url: YouTube video URL.
            output_dir: Directory where the video will be saved.
            cookies_file: Path to a Netscape-format cookies.txt file.
                          Required on server IPs where YouTube blocks bots.
                          Export from your browser with a cookies extension,
                          save as cookies/cookies.txt and reference it in
                          reel_data.json as "cookies": "cookies.txt".

        Returns:
            Absolute path of the downloaded video.
        """

        if not isinstance(url, str) or not url.strip():
            raise ValueError("A valid video URL is required.")

        if not isinstance(output_dir, str) or not output_dir.strip():
            raise ValueError("A valid output directory is required.")

        if cookies_file and not os.path.isfile(cookies_file):
            raise FileNotFoundError(
                f"Cookies file not found: {cookies_file}\n"
                "Export cookies from your browser and save to the path above.\n"
                "See: https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp"
            )

        output_path = Path(output_dir).expanduser().resolve()
        output_path.mkdir(parents=True, exist_ok=True)

        # ── PO Token extractor args ───────────────────────────────────────────
        # bgutil-ytdlp-pot-provider (script mode) uses Node.js in PATH.
        # It auto-detects the server clone at ~/bgutil-ytdlp-pot-provider.
        # The HTTP server takes priority if running on port 4416.
        # On datacenter IPs, PO token alone is NOT enough — cookies are still
        # required to pass the "Sign in to confirm" check. Use both together.
        extractor_args = {
            "youtube": ["player-client=mweb,tv,web_safari"],
        }

        options = {
            # Format fallback chain:
            # 1. Best separate video+audio (merged to mkv)
            # 2. Best single-file with both streams (e.g. mp4)
            # 3. Any best available (last resort)
            "format": "bestvideo+bestaudio/bestvideo*+bestaudio/best",

            # Preserve original quality and merge into MKV
            "merge_output_format": "mkv",

            # Output filename
            "outtmpl": str(
                output_path / "%(title)s [%(id)s].%(ext)s"
            ),

            # Download settings
            "noplaylist": True,
            "overwrites": False,
            "ignoreerrors": False,

            # Network reliability
            "retries": 10,
            "fragment_retries": 10,
            "extractor_retries": 5,
            "file_access_retries": 5,
            "socket_timeout": 30,

            # Fragment downloading
            "concurrent_fragment_downloads": 4,

            # Quality preference (sort within the matched format group)
            "format_sort": ["res", "fps", "vcodec:h264", "acodec:aac"],

            # FFmpeg location
            "ffmpeg_location": self.ffmpeg,

            # Cookies — bypass bot-detection on server/datacenter IPs.
            # Required even when PO token is active on cloud IPs.
            **({"cookiefile": cookies_file} if cookies_file else {}),

            # PO Token provider (bgutil-ytdlp-pot-provider plugin).
            # Helps with format availability; use with cookies on cloud IPs.
            "extractor_args": extractor_args,

            # Output configuration
            "windowsfilenames": os.name == "nt",
            "trim_file_name": 200,

            # Avoid unnecessary output
            "quiet": True,
            "no_warnings": False,
            "noprogress": False,
        }

        try:
            with YoutubeDL(options) as ydl:

                info = ydl.extract_info(
                    url.strip(),
                    download=True
                )

                if not info:
                    raise RuntimeError(
                        "Unable to retrieve video information."
                    )

                # Get the downloaded file path
                filepath = info.get("filepath")

                if not filepath:
                    filepath = ydl.prepare_filename(info)

                    # Account for FFmpeg merging
                    if info.get("requested_formats"):
                        filepath = str(
                            Path(filepath).with_suffix(".mkv")
                        )

                filepath = str(Path(filepath).resolve())

                if not os.path.isfile(filepath):
                    raise RuntimeError(
                        "Download completed but output file "
                        "could not be located."
                    )

                return filepath

        except DownloadError as e:
            msg = str(e)
            # Surface the real cause clearly instead of the secondary symptom.
            if "Sign in to confirm" in msg or "bot" in msg.lower():
                raise RuntimeError(
                    "YouTube blocked the download — cookies required.\n"
                    "Send /cookies to the bot and upload a fresh cookies.txt."
                ) from e
            if "Requested format is not available" in msg:
                raise RuntimeError(
                    "No downloadable format found. This usually means:\n"
                    "  1. Cookies are expired/missing — send /cookies and re-upload.\n"
                    "  2. The video is private, age-restricted, or region-locked.\n"
                    "  3. Node.js is not installed on the server (required by yt-dlp).\n"
                    "     Fix: sudo apt-get install -y nodejs"
                ) from e
            raise RuntimeError(f"YouTube download failed: {e}") from e

        except Exception as e:
            raise RuntimeError(
                f"Download error: {e}"
            ) from e


# ---------------------------------
# Example usage
# ---------------------------------

if __name__ == "__main__":

    downloader = YouTubeDownloader()

    video_url = "https://www.youtube.com/watch?v=UXvY-eJ7ymM"
    output_directory = "downloads"

    try:
        file_path = downloader.download(
            video_url,
            output_directory
        )

        print(f"Download successful!")
        print(f"Saved at: {file_path}")

    except Exception as error:
        print(f"Error: {error}")
