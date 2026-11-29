
from __future__ import annotations

import logging
import mimetypes
import os
import random
import time

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Callable

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload


class YouTubeUploader:
    """
    YouTube Data API v3 uploader.

    Supports:
        - OAuth token loading and automatic refresh
        - Resumable video uploads
        - Upload progress callbacks
        - Video metadata
        - Scheduled publishing
        - Custom thumbnails
        - Video processing status
        - Retry with exponential backoff
    """

    SCOPES = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube",          # required for set_thumbnail
        "https://www.googleapis.com/auth/youtube.readonly",
    ]

    RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

    VIDEO_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB
    THUMBNAIL_MAX_SIZE = 50 * 1024 * 1024

    def __init__(
        self,
        token_file: str = "credentials/token.json",
        max_retries: int = 8,
        retry_delay: float = 2.0,
        timeout: int = 120,
        log_file: Optional[str] = "logs/uploader.log",
    ):
        self.token_file = Path(token_file)
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.timeout = timeout

        self.youtube = None

        self._setup_logger(log_file)

    def _setup_logger(self, log_file):
        self.logger = logging.getLogger("YouTubeUploader")
        self.logger.setLevel(logging.INFO)

        if self.logger.handlers:
            return

        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(message)s"
        )

        console = logging.StreamHandler()
        console.setFormatter(formatter)
        self.logger.addHandler(console)

        if log_file:
            log_path = Path(log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)

            file_handler = logging.FileHandler(log_path)
            file_handler.setFormatter(formatter)
            self.logger.addHandler(file_handler)

    def authenticate(self):
        """Load OAuth credentials and refresh expired access tokens."""

        if not self.token_file.is_file():
            raise FileNotFoundError(
                f"OAuth token not found: {self.token_file}"
            )

        creds = Credentials.from_authorized_user_file(
            str(self.token_file),
            scopes=self.SCOPES,
        )

        if not creds.valid:

            if creds.expired and creds.refresh_token:
                try:
                    self.logger.info("Refreshing OAuth access token...")
                    creds.refresh(Request())

                except RefreshError as exc:
                    raise RuntimeError(
                        "OAuth refresh failed. Reauthorization is required."
                    ) from exc

            else:
                raise RuntimeError(
                    "Invalid OAuth credentials. "
                    "A valid refresh token is required."
                )

        # Persist updated credentials.
        self.token_file.parent.mkdir(parents=True, exist_ok=True)

        temp_file = self.token_file.with_suffix(".tmp")

        temp_file.write_text(
            creds.to_json(),
            encoding="utf-8",
        )

        os.chmod(temp_file, 0o600)
        temp_file.replace(self.token_file)

        self.youtube = build(
            "youtube",
            "v3",
            credentials=creds,
            cache_discovery=False,
        )

        self.logger.info("YouTube authentication successful.")

        return True

    def _require_auth(self):
        if self.youtube is None:
            self.authenticate()

    @staticmethod
    def _validate_video(video_path):
        path = Path(video_path).expanduser().resolve()

        if not path.is_file():
            raise FileNotFoundError(f"Video not found: {path}")

        if path.stat().st_size == 0:
            raise ValueError("Video file is empty.")

        mime_type, _ = mimetypes.guess_type(str(path))

        if not mime_type or not mime_type.startswith("video/"):
            raise ValueError(
                f"Unsupported or unknown video MIME type: {mime_type}"
            )

        return path, mime_type

    @staticmethod
    def _normalize_publish_time(publish_at):
        if publish_at is None:
            return None

        if isinstance(publish_at, datetime):
            dt = publish_at

        elif isinstance(publish_at, str):
            dt = datetime.fromisoformat(
                publish_at.replace("Z", "+00:00")
            )

        else:
            raise TypeError(
                "publish_at must be an ISO-8601 string or datetime."
            )

        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError(
                "publish_at must include a timezone."
            )

        dt = dt.astimezone(timezone.utc)

        if dt <= datetime.now(timezone.utc):
            raise ValueError(
                "Scheduled publishing time must be in the future."
            )

        return dt.isoformat(timespec="seconds").replace("+00:00", "Z")

    def _execute_with_retry(self, operation, description="API request"):
        """Execute an API operation with bounded exponential backoff."""

        for attempt in range(self.max_retries + 1):

            try:
                return operation()

            except HttpError as exc:
                status = exc.resp.status

                if status not in self.RETRYABLE_STATUS_CODES:
                    self.logger.error(
                        "%s failed: HTTP %s - %s",
                        description,
                        status,
                        exc,
                    )
                    raise

                error = exc

            except (OSError, TimeoutError) as exc:
                error = exc

            if attempt >= self.max_retries:
                raise RuntimeError(
                    f"{description} failed after "
                    f"{self.max_retries + 1} attempts."
                ) from error

            delay = min(
                self.retry_delay * (2 ** attempt),
                60,
            )

            delay += random.uniform(0, 1)

            self.logger.warning(
                "%s failed. Retrying in %.1f seconds (%d/%d).",
                description,
                delay,
                attempt + 1,
                self.max_retries,
            )

            time.sleep(delay)

    def upload_video(
        self,
        video_path: str,
        title: str,
        description: str = "",
        tags: Optional[list[str]] = None,
        category_id: str = "22",
        privacy_status: str = "private",
        publish_at=None,
        thumbnail_path: Optional[str] = None,
        language: Optional[str] = None,
        made_for_kids: Optional[bool] = None,
        notify_subscribers: bool = True,
        progress_callback: Optional[Callable[[float], None]] = None,
    ):
        """
        Upload a video.

        Args:
            video_path: Local video file.
            title: Video title.
            description: Video description.
            tags: List of tags.
            category_id: YouTube video category ID.
            privacy_status: public/private/unlisted.
            publish_at: Timezone-aware datetime or ISO-8601 string.
            thumbnail_path: Optional custom thumbnail.
            language: Optional BCP-47 language code.
            made_for_kids: Optional audience declaration.
            notify_subscribers: Notify subscribers on publication.
            progress_callback: Receives upload progress percentage.

        Returns:
            Dictionary containing video ID, URL and API response.
        """

        self._require_auth()

        # Validate inputs.
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Video title cannot be empty.")

        if len(title) > 100:
            raise ValueError("Video title cannot exceed 100 characters.")

        if not isinstance(description, str):
            raise TypeError("Description must be a string.")

        if len(description) > 5000:
            raise ValueError("Description cannot exceed 5000 characters.")

        if privacy_status not in {"public", "private", "unlisted"}:
            raise ValueError("Invalid privacy status.")

        if not isinstance(notify_subscribers, bool):
            raise TypeError("notify_subscribers must be boolean.")

        if made_for_kids is not None and not isinstance(made_for_kids, bool):
            raise TypeError("made_for_kids must be boolean or None.")

        if tags is not None:
            if isinstance(tags, str) or not all(
                isinstance(tag, str) and tag.strip()
                for tag in tags
            ):
                raise ValueError("tags must be a list of non-empty strings.")

        scheduled_time = self._normalize_publish_time(publish_at)

        if scheduled_time and privacy_status != "private":
            raise ValueError(
                "Scheduled videos must initially be private."
            )

        path, mime_type = self._validate_video(video_path)

        # Construct metadata.
        snippet = {
            "title": title.strip(),
            "description": description,
            "categoryId": str(category_id),
        }

        if tags:
            snippet["tags"] = tags

        if language:
            snippet["defaultLanguage"] = language

        status = {
            "privacyStatus": privacy_status,
        }

        if scheduled_time:
            status["publishAt"] = scheduled_time

        if made_for_kids is not None:
            status["selfDeclaredMadeForKids"] = made_for_kids

        body = {
            "snippet": snippet,
            "status": status,
        }

        media = MediaFileUpload(
            str(path),
            mimetype=mime_type,
            chunksize=self.VIDEO_CHUNK_SIZE,
            resumable=True,
        )

        request = self.youtube.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
            notifySubscribers=notify_subscribers,
        )

        self.logger.info("Starting upload: %s", path.name)
        self.logger.info("File size: %.2f MB", path.stat().st_size / 1048576)

        response = None
        retries = 0
        last_progress = -1

        while response is None:

            try:
                status_response, response = request.next_chunk()

                if status_response:
                    progress = int(status_response.progress() * 100)

                    if progress != last_progress:
                        last_progress = progress

                        self.logger.info(
                            "Upload progress: %d%%",
                            progress,
                        )

                        if progress_callback:
                            progress_callback(progress)

                    retries = 0

            except HttpError as exc:

                if exc.resp.status not in self.RETRYABLE_STATUS_CODES:
                    self.logger.exception("Upload API error.")
                    raise

                error = exc
                retries += 1

            except (OSError, TimeoutError) as exc:
                error = exc
                retries += 1

            if response is None and retries:
                if retries > self.max_retries:
                    raise RuntimeError(
                        "Upload failed after maximum retry attempts."
                    ) from error

                delay = min(
                    self.retry_delay * (2 ** (retries - 1)),
                    60,
                ) + random.uniform(0, 1)

                self.logger.warning(
                    "Upload interrupted. Retrying in %.1f seconds.",
                    delay,
                )

                time.sleep(delay)

        video_id = response.get("id")

        if not video_id:
            raise RuntimeError(
                "Upload completed but YouTube returned no video ID."
            )

        result = {
            "success": True,
            "video_id": video_id,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "title": title,
            "privacy_status": privacy_status,
            "scheduled_at": scheduled_time,
            "thumbnail": None,
            "thumbnail_error": None,
            "response": response,
        }

        self.logger.info("Video uploaded successfully: %s", video_id)

        if progress_callback:
            progress_callback(100)

        if thumbnail_path:
            try:
                result["thumbnail"] = self.set_thumbnail(
                    video_id,
                    thumbnail_path,
                )

            except Exception as exc:
                result["thumbnail_error"] = str(exc)
                self.logger.exception(
                    "Video uploaded, but thumbnail upload failed."
                )

        return result

    def set_thumbnail(self, video_id: str, thumbnail_path: str):
        """Upload a custom thumbnail for an existing video."""

        self._require_auth()

        path = Path(thumbnail_path).expanduser().resolve()

        if not path.is_file():
            raise FileNotFoundError(f"Thumbnail not found: {path}")

        size = path.stat().st_size

        if size == 0 or size > self.THUMBNAIL_MAX_SIZE:
            raise ValueError("Thumbnail must be between 1 byte and 50 MB.")

        mime_type, _ = mimetypes.guess_type(str(path))

        if mime_type not in {"image/jpeg", "image/png"}:
            raise ValueError("Thumbnail must be JPEG or PNG.")

        media = MediaFileUpload(
            str(path),
            mimetype=mime_type,
            resumable=True,
        )

        request = self.youtube.thumbnails().set(
            videoId=video_id,
            media_body=media,
        )

        response = self._execute_with_retry(
            request.execute,
            "Thumbnail upload",
        )

        self.logger.info("Thumbnail uploaded for %s", video_id)

        return response

    def get_video_status(self, video_id: str):
        """Retrieve video upload, publication and processing status."""

        self._require_auth()

        response = self._execute_with_retry(
            lambda: self.youtube.videos().list(
                part="status,processingDetails,snippet",
                id=video_id,
            ).execute(),
            "Video status request",
        )

        items = response.get("items", [])

        if not items:
            raise ValueError(f"Video not found: {video_id}")

        video = items[0]

        return {
            "video_id": video_id,
            "title": video.get("snippet", {}).get("title"),
            "upload_status": video.get("status", {}).get("uploadStatus"),
            "privacy_status": video.get("status", {}).get("privacyStatus"),
            "processing_status": video.get(
                "processingDetails", {}
            ).get("processingStatus"),
            "processing_failure_reason": video.get(
                "processingDetails", {}
            ).get("processingFailureReason"),
            "rejection_reason": video.get(
                "status", {}
            ).get("rejectionReason"),
        }
