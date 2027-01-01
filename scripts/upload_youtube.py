#!/usr/bin/env python3
"""Upload a video to YouTube using the YouTube Data API v3.

Uses the OAuth2 refresh-token flow so no browser interaction is needed,
making it suitable for CI/CD environments like GitHub Actions.

Usage:
    python scripts/upload_youtube.py \
        --video-file storage/tasks/<id>/final-1.mp4 \
        --title "How AI is changing everyday life" \
        --description "An AI-generated short about artificial intelligence."

Required environment variables:
    YOUTUBE_CLIENT_ID       OAuth2 client ID from Google Cloud Console
    YOUTUBE_CLIENT_SECRET   OAuth2 client secret
    YOUTUBE_REFRESH_TOKEN   Long-lived refresh token from one-time OAuth flow

Optional environment variables:
    TOPIC_NICHE             "animal" switches tags/description/category to the
                             animal-content set. Defaults to "general" (original
                             behaviour) when unset — matches the same variable
                             already set by pick_topic.py / animal-video.yml.
    YOUTUBE_PUBLISH_AT      RFC 3339 UTC time for a scheduled private upload.
    THUMBNAIL_ENABLED       "1" sets a custom thumbnail after the upload.
    THUMBNAIL_PATH          The image (default: thumbnail.jpg next to the video).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
from pathlib import Path

import requests

YOUTUBE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"

YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
YOUTUBE_THUMBNAIL_URL = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"

THUMBNAIL_MAX_BYTES = 2_000_000
THUMBNAIL_ATTEMPTS = 3
THUMBNAIL_RETRY_WAITS = (60, 180)
THUMBNAIL_FIRST_DELAY = 90  # Seconds after the upload when processing cannot be polled.
THUMBNAIL_CONFIRM_DELAY = 240
THUMBNAIL_POLL_INTERVAL = 20
THUMBNAIL_POLL_LIMIT = 480
THUMBNAIL_BUDGET = 690  # Total seconds of waiting, kept under 12 minutes.

# Retry configuration for transient upload failures.
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 5

NICHE = os.environ.get("TOPIC_NICHE", "general").strip().lower()

# YouTube video category IDs.
CATEGORY_SCIENCE_TECH = "28"
CATEGORY_PETS_ANIMALS = "15"


def _is_publish_at_rejection(response: requests.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        errors = response.json().get("error", {}).get("errors", [])
    except (ValueError, AttributeError):
        return False
    return any(
        any(
            marker in str(error.get("reason", "")).lower()
            for marker in ("publishat", "invalidpublishat")
        )
        for error in errors
        if isinstance(error, dict)
    )


def get_access_token(
    client_id: str, client_secret: str, refresh_token: str
) -> str:
    """Exchange a refresh token for a short-lived access token."""
    resp = requests.post(
        YOUTUBE_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        print(
            f"ERROR: Token exchange failed ({resp.status_code}): {resp.text}",
            file=sys.stderr,
        )
        sys.exit(1)
    token = resp.json().get("access_token")
    if not token:
        print("ERROR: No access_token in response", file=sys.stderr)
        sys.exit(1)
    print("✓ Access token obtained", file=sys.stderr)
    return token


def upload_video(
    access_token: str,
    video_file: str,
    title: str,
    description: str,
    tags: list[str],
    category_id: str = CATEGORY_SCIENCE_TECH,
    privacy_status: str = "public",
) -> dict:
    """Upload a video using the YouTube resumable-upload protocol."""
    publish_at = os.environ.get("YOUTUBE_PUBLISH_AT", "").strip()
    metadata = {
        "snippet": {
            "title": title[:100],  # YouTube title limit
            "description": description[:5000],
            "tags": tags[:30],  # YouTube allows max ~500 chars of tags
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
            "embeddable": True,
        },
    }
    if publish_at:
        metadata["status"]["privacyStatus"] = "private"
        metadata["status"]["publishAt"] = publish_at

    file_size = os.path.getsize(video_file)
    print(
        f"Uploading {video_file} ({file_size / 1_048_576:.1f} MB)...",
        file=sys.stderr,
    )

    # Step 1: Initiate a resumable upload session.
    init_resp = requests.post(
        f"{YOUTUBE_UPLOAD_URL}?uploadType=resumable&part=snippet,status",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
            "X-Upload-Content-Length": str(file_size),
            "X-Upload-Content-Type": "video/mp4",
        },
        json=metadata,
        timeout=30,
    )
    if publish_at and _is_publish_at_rejection(init_resp):
        print(
            "publishAt rejected, uploading with the previous behaviour",
            file=sys.stderr,
        )
        metadata["status"] = {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
            "embeddable": True,
        }
        init_resp = requests.post(
            f"{YOUTUBE_UPLOAD_URL}?uploadType=resumable&part=snippet,status",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=utf-8",
                "X-Upload-Content-Length": str(file_size),
                "X-Upload-Content-Type": "video/mp4",
            },
            json=metadata,
            timeout=30,
        )
    if init_resp.status_code not in (200, 308):
        print(
            f"ERROR: Upload init failed ({init_resp.status_code}): {init_resp.text}",
            file=sys.stderr,
        )
        sys.exit(1)

    upload_url = init_resp.headers.get("Location")
    if not upload_url:
        print("ERROR: No Location header in upload init response", file=sys.stderr)
        sys.exit(1)

    # Step 2: Upload the video bytes (with retry for transient failures).
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with open(video_file, "rb") as f:
                upload_resp = requests.put(
                    upload_url,
                    headers={
                        "Content-Length": str(file_size),
                        "Content-Type": "video/mp4",
                    },
                    data=f,
                    timeout=600,
                )
            if upload_resp.status_code in (200, 201):
                break
            print(
                f"WARNING: Upload attempt {attempt} returned {upload_resp.status_code}",
                file=sys.stderr,
            )
        except requests.RequestException as exc:
            print(
                f"WARNING: Upload attempt {attempt} failed: {exc}",
                file=sys.stderr,
            )
        if attempt < MAX_RETRIES:
            wait = RETRY_BACKOFF_SECONDS * attempt
            print(f"Retrying in {wait}s...", file=sys.stderr)
            time.sleep(wait)
    else:
        print("ERROR: All upload attempts failed", file=sys.stderr)
        sys.exit(1)

    result = upload_resp.json()
    video_id = result.get("id", "unknown")
    print(
        f"✓ Upload complete: https://youtube.com/shorts/{video_id}",
        file=sys.stderr,
    )
    return result


# ── Custom thumbnail ─────────────────────────────────────────────────────────


class YouTubeAPIError(Exception):
    """An error answer from the YouTube API."""

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(f"HTTP {status} {reason}: {message}")
        self.status, self.reason, self.message = status, reason, message

    @classmethod
    def from_response(cls, response: requests.Response) -> YouTubeAPIError:
        reason, message = "unknown", ""
        try:
            error = response.json()["error"]
            message = str(error.get("message", ""))
            reason = str((error.get("errors") or [{}])[0].get("reason") or error.get("status") or reason)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            message = (response.text or "")[:300]
        return cls(response.status_code, reason, " ".join(message.split()))


class YouTubeClient:
    """The two YouTube calls a thumbnail needs."""

    def __init__(self, access_token: str) -> None:
        self._headers = {"Authorization": f"Bearer {access_token}"}

    def video_status(self, video_id: str) -> dict:
        response = requests.get(
            YOUTUBE_VIDEOS_URL,
            params={"part": "status,processingDetails", "id": video_id},
            headers=self._headers,
            timeout=30,
        )
        if response.status_code != 200:
            raise YouTubeAPIError.from_response(response)
        items = response.json().get("items") or [{}]
        return items[0]

    def set_thumbnail(self, video_id: str, image: bytes) -> int:
        response = requests.post(
            YOUTUBE_THUMBNAIL_URL,
            params={"videoId": video_id, "uploadType": "media"},
            headers={**self._headers, "Content-Type": "image/jpeg"},
            data=image,
            timeout=60,
        )
        if response.status_code != 200:
            raise YouTubeAPIError.from_response(response)
        return response.status_code


class _Waiter:
    """Sleeps, but never longer in total than the budget."""

    def __init__(self, budget: float) -> None:
        self._budget, self._slept, self._started = budget, 0.0, time.monotonic()

    def wait(self, seconds: float) -> bool:
        """Sleep and return True, or return False when the budget is used up."""
        used = max(self._slept, time.monotonic() - self._started)
        seconds = min(seconds, self._budget - used)
        if seconds <= 0:
            return False
        time.sleep(seconds)
        self._slept += seconds
        return True


def _thumbnail_log(message: str) -> None:
    print(f"thumbnail: {message}", file=sys.stderr, flush=True)


def _thumbnail_bytes(path: Path) -> bytes:
    """Return the image as a JPEG under 2 MB, re-encoding it only when needed."""
    from PIL import Image

    data = path.read_bytes()
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        size, is_jpeg, picture = image.size, image.format == "JPEG", image.convert("RGB")
    quality = 90
    while not is_jpeg or len(data) >= THUMBNAIL_MAX_BYTES:
        if quality < 30:
            raise ValueError("image cannot be made smaller than 2 MB")
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG", quality=quality, optimize=True)
        data, is_jpeg, quality = buffer.getvalue(), True, quality - 15
    _thumbnail_log(f"image {path.name}, {size[0]}x{size[1]}, {len(data) / 1024:.0f} KB")
    return data


def _wait_until_processed(youtube: YouTubeClient, video_id: str, waiter: _Waiter) -> bool | None:
    """True once processed, False if that stays unknown, None if it cannot be read."""
    for _ in range(THUMBNAIL_POLL_LIMIT // THUMBNAIL_POLL_INTERVAL + 1):
        try:
            video = youtube.video_status(video_id)
        except YouTubeAPIError as error:
            if error.status == 403 and "insufficient" in f"{error.reason} {error.message}".lower():
                _thumbnail_log("cannot read processing status (token scope), using fixed delays")
                return None
            if error.status < 500 and error.status != 429:
                _thumbnail_log(f"cannot read processing status ({error}), using fixed delays")
                return None
            _thumbnail_log(f"processing status not available yet ({error})")
        except requests.RequestException as error:
            _thumbnail_log(f"processing status not available yet ({type(error).__name__})")
        else:
            processing = (video.get("processingDetails") or {}).get("processingStatus", "unknown")
            uploaded = (video.get("status") or {}).get("uploadStatus", "unknown")
            _thumbnail_log(f"processingStatus={processing} uploadStatus={uploaded}")
            if processing == "succeeded" or uploaded == "processed":
                return True
            if processing in ("failed", "terminated") or uploaded in ("failed", "rejected", "deleted"):
                return False
        if not waiter.wait(THUMBNAIL_POLL_INTERVAL):
            break
    _thumbnail_log("processing not confirmed in time, trying anyway")
    return False


def _is_retryable(error: YouTubeAPIError) -> bool:
    if error.status >= 500 or error.status == 429:
        return True
    if error.status == 404:
        return error.reason == "videoNotFound"
    text = f"{error.reason} {error.message}".lower()
    still_processing = "processing" in text or "not been processed" in text or "not processed" in text
    return error.status in (400, 403) and error.reason != "invalidImage" and still_processing


def _set_thumbnail(youtube: YouTubeClient, video_id: str, path: Path, uploaded_at: float) -> bool:
    image = _thumbnail_bytes(path)
    waiter = _Waiter(THUMBNAIL_BUDGET)
    processed = _wait_until_processed(youtube, video_id, waiter)
    if processed is None:
        waiter.wait(THUMBNAIL_FIRST_DELAY - (time.monotonic() - uploaded_at))

    for attempt in range(1, THUMBNAIL_ATTEMPTS + 1):
        _thumbnail_log(f"attempt {attempt}/{THUMBNAIL_ATTEMPTS} for video {video_id}")
        try:
            status = youtube.set_thumbnail(video_id, image)
            _thumbnail_log(f"HTTP {status}")
            break
        except YouTubeAPIError as error:
            _thumbnail_log(f"HTTP {error.status} reason={error.reason} message={error.message}")
            failure = f"HTTP {error.status} {error.reason}"
            if not _is_retryable(error):
                _thumbnail_log(f"FAILED ({failure}, not retryable)")
                return False
            if attempt == THUMBNAIL_ATTEMPTS or not waiter.wait(THUMBNAIL_RETRY_WAITS[attempt - 1]):
                _thumbnail_log(f"FAILED ({failure})")
                return False

    # A thumbnail set before processing ends may silently not be applied: set it again.
    if not processed and waiter.wait(THUMBNAIL_CONFIRM_DELAY):
        try:
            _thumbnail_log(f"setting it once more: HTTP {youtube.set_thumbnail(video_id, image)}")
        except Exception as error:  # The first call already succeeded.
            detail = error if isinstance(error, YouTubeAPIError) else type(error).__name__
            _thumbnail_log(f"WARNING: second call failed ({detail}), the first one was accepted")
    _thumbnail_log("set OK")
    return True


def set_thumbnail(
    youtube: YouTubeClient, video_id: str, path: str | Path, uploaded_at: float | None = None
) -> bool:
    """Set a custom thumbnail. Logs every step, never raises, returns True on success."""
    try:
        started = time.monotonic() if uploaded_at is None else uploaded_at
        return _set_thumbnail(youtube, video_id, Path(path), started)
    except Exception as error:
        # Only our own messages are shown: others could contain request details.
        detail = f": {error}" if isinstance(error, (ValueError, OSError, YouTubeAPIError)) and not isinstance(
            error, requests.RequestException) else ""
        _thumbnail_log(f"FAILED ({type(error).__name__}{detail})")
        return False


def add_thumbnail(access_token: str, video_id: str | None, video_file: str, uploaded_at: float) -> bool:
    """Set the thumbnail of a finished upload when it is enabled and available."""
    if os.environ.get("THUMBNAIL_ENABLED", "").strip() != "1":
        return False
    path = Path(os.environ.get("THUMBNAIL_PATH", "").strip() or Path(video_file).with_name("thumbnail.jpg"))
    if not path.is_file():
        _thumbnail_log(f"WARNING: no image at {path}, YouTube will choose the thumbnail")
        return False
    if not video_id:
        _thumbnail_log("FAILED (the upload returned no video id)")
        return False
    return set_thumbnail(YouTubeClient(access_token), video_id, path, uploaded_at)


def _format_general_metadata(clean_topic: str) -> tuple[str, list[str]]:
    """Original description + tags, used when TOPIC_NICHE is not 'animal'."""
    description = (
        f"✨ {clean_topic}\n\n"
        "💡 Watch till the end for the full breakdown!\n\n"
        "👍 Like if you learned something new today!\n"
        "💬 Drop your thoughts or experience in the comments below!\n"
        "🔔 Subscribe for daily life-changing insights, facts & tips!\n\n"
        "#shorts #viral #trending #fyp #foryou #knowledge #insights "
        "#education #mindset #facts #lifehacks #ytshorts #dailyinsights #productivity"
    )
    tags = [
        "shorts",
        "youtube shorts",
        "viral",
        "trending",
        "fyp",
        "foryou",
        "explore",
        "facts",
        "knowledge",
        "insights",
        "life tips",
        "education",
        "mindset",
        "motivation",
        "tech",
        "science",
        "finance",
        "yt shorts",
        "daily shorts",
    ]
    return description, tags


def _format_animal_metadata(clean_topic: str) -> tuple[str, list[str]]:
    """Animal-niche description + tags."""
    description = (
        f"🐾 {clean_topic}\n\n"
        "💡 Watch till the end for the full story!\n\n"
        "👍 Like if you love wildlife and nature!\n"
        "💬 Tell us your favorite animal fact in the comments!\n"
        "🔔 Subscribe for daily animal facts, wildlife stories & nature videos!\n\n"
        "#shorts #animal #animals #wildlife #nature #wildlifephotography "
        "#animalfacts #naturelovers #animallovers #wildlifeplanet #ytshorts "
        "#fyp #viral #trending #earth"
    )
    tags = [
        "shorts",
        "youtube shorts",
        "animal",
        "animals",
        "wildlife",
        "nature",
        "wildlife photography",
        "animal facts",
        "nature lovers",
        "animal lovers",
        "wild animals",
        "wildlife planet",
        "animal kingdom",
        "fyp",
        "viral",
        "trending",
        "yt shorts",
        "earth",
        "planet earth",
    ]
    return description, tags


def format_viral_metadata(
    topic: str,
    custom_description: str = "",
    custom_tags: str = "",
    niche: str = "general",
) -> tuple[str, str, list[str]]:
    """Format high-converting, viral YouTube Shorts title, description, and tags."""
    clean_topic = topic.strip()

    # 1. Title formatting with viral tags
    title_tag = "#shorts #animal" if niche == "animal" else "#shorts #viral"
    title_suffix = f" 🔥 {title_tag}"
    if "#shorts" not in clean_topic.lower():
        max_len = 100 - len(title_suffix)
        trimmed = clean_topic[:max_len].rstrip() if len(clean_topic) > max_len else clean_topic
        title = f"{trimmed}{title_suffix}"
    else:
        title = clean_topic[:100]

    # 2. High-engagement Description without any tool/bot mentions
    if custom_description.strip() and "moneyprinter" not in custom_description.lower():
        description = custom_description.strip()
        _, default_tags = (
            _format_animal_metadata(clean_topic)
            if niche == "animal"
            else _format_general_metadata(clean_topic)
        )
    elif niche == "animal":
        description, default_tags = _format_animal_metadata(clean_topic)
    else:
        description, default_tags = _format_general_metadata(clean_topic)

    # 3. High-volume SEO Tags
    if custom_tags.strip():
        tags = [t.strip() for t in custom_tags.split(",") if t.strip()]
    else:
        tags = default_tags

    return title, description, tags


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload a video to YouTube")
    parser.add_argument(
        "--video-file", required=True, help="Path to the .mp4 file"
    )
    parser.add_argument("--title", required=True, help="Video title or topic")
    parser.add_argument(
        "--description", default="", help="Optional custom video description"
    )
    parser.add_argument(
        "--tags",
        default="",
        help="Optional comma-separated tags",
    )
    parser.add_argument(
        "--privacy",
        default="public",
        choices=["public", "unlisted", "private"],
        help="Video privacy status",
    )
    args = parser.parse_args()

    # ── Read credentials from environment ───────────────────────────────
    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()

    missing = []
    if not client_id:
        missing.append("YOUTUBE_CLIENT_ID")
    if not client_secret:
        missing.append("YOUTUBE_CLIENT_SECRET")
    if not refresh_token:
        missing.append("YOUTUBE_REFRESH_TOKEN")
    if missing:
        print(
            f"ERROR: Missing required environment variables: {', '.join(missing)}",
            file=sys.stderr,
        )
        sys.exit(1)

    if not os.path.isfile(args.video_file):
        print(f"ERROR: Video file not found: {args.video_file}", file=sys.stderr)
        sys.exit(1)

    # ── Format Viral Metadata (niche-aware) ───────────────────────────
    title, description, tags = format_viral_metadata(
        topic=args.title,
        custom_description=args.description,
        custom_tags=args.tags,
        niche=NICHE,
    )

    category_id = CATEGORY_PETS_ANIMALS if NICHE == "animal" else CATEGORY_SCIENCE_TECH

    # ── Execute ─────────────────────────────────────────────────────────
    access_token = get_access_token(client_id, client_secret, refresh_token)

    result = upload_video(
        access_token=access_token,
        video_file=args.video_file,
        title=title,
        description=description,
        tags=tags,
        category_id=category_id,
        privacy_status=args.privacy,
    )

    uploaded_at = time.monotonic()

    # JSON result to stdout for the workflow to capture if needed.
    print(json.dumps(result, indent=2), flush=True)

    add_thumbnail(access_token, result.get("id"), args.video_file, uploaded_at)


if __name__ == "__main__":
    main()
