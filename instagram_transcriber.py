from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from faster_whisper import WhisperModel
from playwright.async_api import BrowserContext, Page, async_playwright
from yt_dlp import YoutubeDL


STATE_DB = Path("state.sqlite3")
TRANSCRIPTS_DIR = Path("transcripts")
MEDIA_DIR = Path("media")


# ============================================================
# DATA
# ============================================================


@dataclass
class Reel:
    reel_id: str
    url: str
    username: str
    posted_at: str | None = None


# ============================================================
# SQLITE STATE / DEDUPLICATION
# ============================================================


class State:
    def __init__(self, path: Path = STATE_DB):
        self.conn = sqlite3.connect(path)

        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_reels (
                reel_id TEXT PRIMARY KEY,
                reel_url TEXT NOT NULL,
                username TEXT NOT NULL,
                transcript_path TEXT NOT NULL,
                processed_at TEXT NOT NULL
            )
            """
        )

        self.conn.commit()

    def is_processed(self, reel_id: str) -> bool:
        row = self.conn.execute(
            """
            SELECT 1
            FROM processed_reels
            WHERE reel_id = ?
            """,
            (reel_id,),
        ).fetchone()

        return row is not None

    def mark_processed(
        self,
        reel: Reel,
        transcript_path: Path,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO processed_reels
            (
                reel_id,
                reel_url,
                username,
                transcript_path,
                processed_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                reel.reel_id,
                reel.url,
                reel.username,
                str(transcript_path),
                datetime.now(timezone.utc).isoformat(),
            ),
        )

        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# ============================================================
# HELPERS
# ============================================================


def normalize_username(username: str) -> str:
    username = username.strip().lstrip("@")

    if not re.fullmatch(r"[A-Za-z0-9._]+", username):
        raise ValueError("Invalid Instagram username.")

    return username


def reel_id_from_url(url: str) -> str:
    match = re.search(r"/reel/([^/?#]+)/?", url)

    if not match:
        raise ValueError(
            f"Could not determine Reel ID from URL: {url}"
        )

    return match.group(1)


def safe_date_from_iso(value: str | None) -> str | None:
    if not value:
        return None

    match = re.match(
        r"(\d{4}-\d{2}-\d{2})",
        value,
    )

    return match.group(1) if match else None


def yaml_quote(value: str | None) -> str:
    if value is None:
        return '""'

    return json.dumps(
        str(value),
        ensure_ascii=False,
    )


# ============================================================
# PLAYWRIGHT / INSTAGRAM
# ============================================================


class InstagramBrowser:
    def __init__(self, profile_dir: Path):
        self.profile_dir = profile_dir
        self._pw = None
        self.context: BrowserContext | None = None

    async def __aenter__(self) -> BrowserContext:
        self._pw = await async_playwright().start()

        self.context = (
            await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=False,
                viewport={
                    "width": 1280,
                    "height": 900,
                },
                locale="en-US",
            )
        )

        return self.context

    async def __aexit__(
        self,
        exc_type,
        exc,
        tb,
    ):
        if self.context is not None:
            await self.context.close()

        if self._pw is not None:
            await self._pw.stop()


async def login(profile_dir: Path) -> None:
    async with InstagramBrowser(profile_dir) as context:

        if context.pages:
            page = context.pages[0]
        else:
            page = await context.new_page()

        await page.goto(
            "https://www.instagram.com/",
            wait_until="domcontentloaded",
        )

        print(
            "\n"
            "Instagram browser opened.\n\n"
            "1. Log into Instagram normally.\n"
            "2. Make sure your home feed loads.\n"
            "3. Come back to Terminal.\n"
            "4. Press Enter.\n\n"
            "Your Instagram password is not stored by this script.\n"
        )

        await asyncio.to_thread(input)


async def looks_blocked(page: Page) -> bool:
    url = page.url.lower()

    blocked_urls = (
        "/accounts/login",
        "/challenge/",
        "/checkpoint/",
    )

    if any(x in url for x in blocked_urls):
        return True

    try:
        body = (
            await page.locator("body").inner_text(
                timeout=2500
            )
        ).lower()
    except Exception:
        body = ""

    phrases = (
        "confirm it's you",
        "confirm it’s you",
        "challenge required",
        "please wait a few minutes",
        "we restrict certain activity",
        "suspicious login attempt",
    )

    return any(
        phrase in body
        for phrase in phrases
    )


async def collect_reels(
    page: Page,
    username: str,
    max_reels: int,
) -> list[Reel]:

    profile_url = (
        f"https://www.instagram.com/{username}/reels/"
    )

    print(f"Opening {profile_url}")

    await page.goto(
        profile_url,
        wait_until="domcontentloaded",
    )

    await page.wait_for_timeout(2500)

    if await looks_blocked(page):
        raise RuntimeError(
            "Instagram is showing a login/challenge/"
            "rate-limit page.\n"
            "Run the login command again or retry later."
        )

    found: dict[str, Reel] = {}

    stagnant_rounds = 0
    last_count = 0

    while (
        len(found) < max_reels
        and stagnant_rounds < 6
    ):

        hrefs = await page.locator(
            'a[href*="/reel/"]'
        ).evaluate_all(
            "(els) => els.map(e => e.href)"
        )

        for href in hrefs:

            try:
                reel_id = reel_id_from_url(href)

            except ValueError:
                continue

            if reel_id not in found:

                found[reel_id] = Reel(
                    reel_id=reel_id,
                    url=(
                        "https://www.instagram.com/"
                        f"reel/{reel_id}/"
                    ),
                    username=username,
                )

            if len(found) >= max_reels:
                break

        if len(found) == last_count:
            stagnant_rounds += 1
        else:
            stagnant_rounds = 0
            last_count = len(found)

        if len(found) >= max_reels:
            break

        await page.evaluate(
            """
            window.scrollTo(
                0,
                document.body.scrollHeight
            )
            """
        )

        await page.wait_for_timeout(
            random.randint(
                1400,
                2400,
            )
        )

        if await looks_blocked(page):
            raise RuntimeError(
                "Instagram started showing a "
                "challenge/rate-limit page.\n"
                "Stop and retry later."
            )

    return list(found.values())[:max_reels]


# ============================================================
# EXPORT PLAYWRIGHT COOKIES FOR YT-DLP
# ============================================================


async def export_cookies_for_ytdlp(
    context: BrowserContext,
    destination: Path,
) -> None:

    cookies = await context.cookies()

    lines = [
        "# Netscape HTTP Cookie File",
        "# Exported from Playwright",
        "",
    ]

    for cookie in cookies:

        domain = cookie["domain"]

        include_subdomains = (
            "TRUE"
            if domain.startswith(".")
            else "FALSE"
        )

        path = cookie.get(
            "path",
            "/",
        )

        secure = (
            "TRUE"
            if cookie.get("secure")
            else "FALSE"
        )

        expires = cookie.get(
            "expires",
            0,
        )

        if not expires or expires < 0:
            expires = 0
        else:
            expires = int(expires)

        name = cookie["name"]
        value = cookie["value"]

        line = "\t".join(
            [
                domain,
                include_subdomains,
                path,
                secure,
                str(expires),
                name,
                value,
            ]
        )

        lines.append(line)

    destination.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    destination.write_text(
        "\n".join(lines),
        encoding="utf-8",
    )


# ============================================================
# YT-DLP DOWNLOAD
# ============================================================


def download_reel_ytdlp(
    reel: Reel,
    output_dir: Path,
    cookie_file: Path,
) -> Path:

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_template = str(
        output_dir
        / f"{reel.reel_id}.%(ext)s"
    )

    options = {

        # Use our logged-in Instagram cookies.
        "cookiefile": str(cookie_file),

        # Prefer a complete MP4 file.
        # Avoid separate video/audio streams where possible.
        "format": "best[ext=mp4]/best",

        "outtmpl": output_template,

        "noplaylist": True,

        "quiet": True,

        "no_warnings": False,
    }

    print("Downloading Reel with yt-dlp...")

    with YoutubeDL(options) as ydl:

        info = ydl.extract_info(
            reel.url,
            download=True,
        )

        # --------------------------------------------------
        # GET POST DATE
        # --------------------------------------------------

        upload_date = info.get(
            "upload_date"
        )

        timestamp = info.get(
            "timestamp"
        )

        if upload_date and len(upload_date) == 8:

            reel.posted_at = (
                f"{upload_date[0:4]}-"
                f"{upload_date[4:6]}-"
                f"{upload_date[6:8]}"
            )

        elif timestamp:

            reel.posted_at = (
                datetime.fromtimestamp(
                    timestamp,
                    tz=timezone.utc,
                ).isoformat()
            )

        # --------------------------------------------------
        # FIND DOWNLOADED FILE
        # --------------------------------------------------

        expected = Path(
            ydl.prepare_filename(info)
        )

    if expected.exists():
        media_path = expected

    else:

        possible_files = list(
            output_dir.glob(
                f"{reel.reel_id}.*"
            )
        )

        # Ignore temporary download files.
        possible_files = [
            p
            for p in possible_files
            if not p.name.endswith(
                (
                    ".part",
                    ".ytdl",
                )
            )
        ]

        if not possible_files:

            raise RuntimeError(
                "yt-dlp finished but no downloaded "
                "media file could be found."
            )

        media_path = max(
            possible_files,
            key=lambda p: p.stat().st_size,
        )

    if not media_path.exists():

        raise RuntimeError(
            "Downloaded media file does not exist."
        )

    if media_path.stat().st_size < 10_000:

        raise RuntimeError(
            "Downloaded Reel is unexpectedly small."
        )

    return media_path


# ============================================================
# WHISPER
# ============================================================


class LocalWhisper:
    def __init__(
        self,
        model_name: str,
    ):

        print(
            f"Loading faster-whisper model: "
            f"{model_name}"
        )

        print(
            "Model may download on first use."
        )

        self.model = WhisperModel(
            model_name,
            device="cpu",
            compute_type="int8",
        )

    def transcribe(
        self,
        media_path: Path,
    ) -> tuple[
        str,
        str | None,
        float | None,
    ]:

        segments, info = (
            self.model.transcribe(
                str(media_path),
                vad_filter=True,
                beam_size=5,
            )
        )

        text_parts: list[str] = []

        last_end = 0.0

        for segment in segments:

            cleaned = (
                segment.text.strip()
            )

            if cleaned:
                text_parts.append(cleaned)

            try:
                last_end = max(
                    last_end,
                    float(segment.end),
                )

            except Exception:
                pass

        transcript = " ".join(
            text_parts
        ).strip()

        language = getattr(
            info,
            "language",
            None,
        )

        duration = getattr(
            info,
            "duration",
            None,
        )

        if (
            duration is None
            and last_end > 0
        ):
            duration = last_end

        return (
            transcript,
            language,
            duration,
        )


# ============================================================
# MARKDOWN
# ============================================================


def transcript_path_for(
    reel: Reel,
) -> Path:

    folder = (
        TRANSCRIPTS_DIR
        / reel.username
    )

    folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    posted_date = safe_date_from_iso(
        reel.posted_at
    )

    if posted_date:

        filename = (
            f"{posted_date}_"
            f"{reel.reel_id}.md"
        )

    else:

        filename = (
            f"{reel.reel_id}.md"
        )

    return folder / filename


def write_markdown(
    reel: Reel,
    transcript: str,
    language: str | None,
    duration: float | None,
) -> Path:

    path = transcript_path_for(
        reel
    )

    transcribed_at = (
        datetime.now(
            timezone.utc
        ).isoformat()
    )

    if duration is not None:

        duration_value = json.dumps(
            round(
                duration,
                2,
            )
        )

    else:

        duration_value = "null"

    content = "\n".join(
        [
            "---",
            (
                "creator: "
                f"{yaml_quote(reel.username)}"
            ),
            (
                "reel_id: "
                f"{yaml_quote(reel.reel_id)}"
            ),
            (
                "reel_url: "
                f"{yaml_quote(reel.url)}"
            ),
            (
                "posted_at: "
                f"{yaml_quote(reel.posted_at)}"
            ),
            (
                "transcribed_at: "
                f"{yaml_quote(transcribed_at)}"
            ),
            (
                "language: "
                f"{yaml_quote(language)}"
            ),
            (
                "duration_seconds: "
                f"{duration_value}"
            ),
            "---",
            "",
            "# Transcript",
            "",
            transcript,
            "",
        ]
    )

    path.write_text(
        content,
        encoding="utf-8",
    )

    return path


# ============================================================
# MAIN SYNC
# ============================================================


async def sync(
    args: argparse.Namespace,
    profile_dir: Path,
) -> None:

    username = normalize_username(
        args.username
    )

    state = State()

    try:

        async with InstagramBrowser(
            profile_dir
        ) as context:

            if context.pages:
                page = context.pages[0]
            else:
                page = (
                    await context.new_page()
                )

            # ------------------------------------------------
            # FIND REELS
            # ------------------------------------------------

            reels = await collect_reels(
                page,
                username,
                args.max_reels,
            )

            if not reels:

                print(
                    "No Reel URLs were found."
                )

                return

            # ------------------------------------------------
            # DEDUPLICATE
            # ------------------------------------------------

            if args.force:

                queue = reels

            else:

                queue = [
                    reel
                    for reel in reels
                    if not state.is_processed(
                        reel.reel_id
                    )
                ]

            print(
                f"\nFound {len(reels)} Reel(s)."
            )

            print(
                f"{len(queue)} Reel(s) "
                "need transcription."
            )

            if not queue:

                print(
                    "Nothing new to process."
                )

                return

            # ------------------------------------------------
            # LOAD WHISPER
            # ------------------------------------------------

            whisper = LocalWhisper(
                args.model
            )

            # ------------------------------------------------
            # MEDIA DIRECTORY
            # ------------------------------------------------

            if args.keep_media:

                media_root = (
                    MEDIA_DIR
                    / username
                )

                media_root.mkdir(
                    parents=True,
                    exist_ok=True,
                )

                temp_dir = None

            else:

                temp_dir = (
                    tempfile.TemporaryDirectory(
                        prefix="ig-reels-"
                    )
                )

                media_root = Path(
                    temp_dir.name
                )

            # ------------------------------------------------
            # EXPORT INSTAGRAM COOKIES
            # ------------------------------------------------

            cookie_file = (
                media_root
                / "instagram-cookies.txt"
            )

            await export_cookies_for_ytdlp(
                context,
                cookie_file,
            )

            print(
                "Instagram session cookies "
                "exported for yt-dlp."
            )

            # ------------------------------------------------
            # PROCESS REELS
            # ------------------------------------------------

            try:

                for index, reel in enumerate(
                    queue,
                    start=1,
                ):

                    print(
                        f"\n"
                        f"[{index}/{len(queue)}] "
                        f"{reel.url}"
                    )

                    media_path = None

                    try:

                        # ------------------------------------
                        # DOWNLOAD WITH YT-DLP
                        # ------------------------------------

                        media_path = (
                            await asyncio.to_thread(
                                download_reel_ytdlp,
                                reel,
                                media_root,
                                cookie_file,
                            )
                        )

                        size_mb = (
                            media_path.stat().st_size
                            / (1024 * 1024)
                        )

                        print(
                            f"Downloaded "
                            f"{size_mb:.1f} MB"
                        )

                        # ------------------------------------
                        # TRANSCRIBE
                        # ------------------------------------

                        print(
                            "Transcribing..."
                        )

                        (
                            transcript,
                            language,
                            duration,
                        ) = (
                            await asyncio.to_thread(
                                whisper.transcribe,
                                media_path,
                            )
                        )

                        if not transcript:

                            raise RuntimeError(
                                "Whisper produced an "
                                "empty transcript. "
                                "The Reel may not contain "
                                "intelligible speech."
                            )

                        # ------------------------------------
                        # SAVE MARKDOWN
                        # ------------------------------------

                        md_path = write_markdown(
                            reel,
                            transcript,
                            language,
                            duration,
                        )

                        state.mark_processed(
                            reel,
                            md_path,
                        )

                        print(
                            f"Saved transcript:\n"
                            f"{md_path}"
                        )

                        # ------------------------------------
                        # DELETE VIDEO
                        # ------------------------------------

                        if (
                            not args.keep_media
                            and media_path.exists()
                        ):

                            media_path.unlink(
                                missing_ok=True
                            )

                    except Exception as exc:

                        print(
                            f"FAILED: {exc}",
                            file=sys.stderr,
                        )

                    # Modest delay between Reels.
                    await page.wait_for_timeout(
                        random.randint(
                            1800,
                            3500,
                        )
                    )

            finally:

                if temp_dir is not None:
                    temp_dir.cleanup()

    finally:

        state.close()


# ============================================================
# CLI
# ============================================================


def build_parser() -> argparse.ArgumentParser:

    parser = argparse.ArgumentParser(
        description=(
            "Transcribe public Instagram "
            "Reels using your logged-in "
            "browser session and save them "
            "as Markdown."
        )
    )

    subparsers = (
        parser.add_subparsers(
            dest="command",
            required=True,
        )
    )

    subparsers.add_parser(
        "login",
        help=(
            "Open the dedicated Instagram "
            "browser profile and log in."
        ),
    )

    sync_parser = (
        subparsers.add_parser(
            "sync",
            help=(
                "Collect and transcribe "
                "Reels from an Instagram user."
            ),
        )
    )

    sync_parser.add_argument(
        "username",
        help=(
            "Instagram username, "
            "with or without @."
        ),
    )

    sync_parser.add_argument(
        "--max-reels",
        type=int,
        default=10,
        help=(
            "Maximum Reel URLs to inspect. "
            "Default: 10."
        ),
    )

    sync_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Retranscribe Reels already "
            "present in state.sqlite3."
        ),
    )

    sync_parser.add_argument(
        "--keep-media",
        action="store_true",
        help=(
            "Keep downloaded media under "
            "media/<username>/."
        ),
    )

    sync_parser.add_argument(
        "--model",
        default=os.getenv(
            "WHISPER_MODEL",
            "small",
        ),
        help=(
            "faster-whisper model. "
            "Default: WHISPER_MODEL or small."
        ),
    )

    return parser


# ============================================================
# ENTRYPOINT
# ============================================================


async def main() -> None:

    load_dotenv()

    parser = build_parser()

    args = parser.parse_args()

    profile_dir = Path(
        os.getenv(
            "IG_BROWSER_PROFILE",
            ".ig-browser-profile",
        )
    )

    if args.command == "login":

        await login(
            profile_dir
        )

        return

    if args.command == "sync":

        if args.max_reels < 1:

            parser.error(
                "--max-reels must "
                "be at least 1"
            )

        await sync(
            args,
            profile_dir,
        )


if __name__ == "__main__":

    try:

        asyncio.run(
            main()
        )

    except KeyboardInterrupt:

        print(
            "\nStopped."
        )