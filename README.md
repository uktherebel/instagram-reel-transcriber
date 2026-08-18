# Instagram Reel Transcriber

A local CLI that uses your own logged-in Instagram browser session to collect public Reels from a specified profile, transcribe them locally with `faster-whisper`, and save each transcript as Markdown.

No OpenAI API. No Notion.

## Pipeline

```text
Instagram public profile
        ↓
collect Reel URLs
        ↓
download each Reel temporarily
        ↓
faster-whisper transcribes locally
        ↓
transcripts/<username>/<date>_<reel-id>.md
        ↓
temporary video is deleted
```

`state.sqlite3` remembers which Reels have already been processed.

## Boundaries

- You log into Instagram yourself.
- Your Instagram password is never requested or stored by this script.
- It only targets content your logged-in account can normally view.
- It does not bypass CAPTCHAs, login challenges, private-account restrictions, rate limits, or other access controls.
- Instagram may change its website structure, so the ingestion code may occasionally need maintenance.

## Requirements

- Python 3.10+
- macOS, Linux, or Windows
- An Instagram account
- Internet access
- Internet access the first time the Whisper model is downloaded

`faster-whisper` uses PyAV to decode the downloaded MP4, so a separate system FFmpeg installation is not required for this version.

## Install

### macOS / Linux

```bash
cd instagram-reel-transcriber

python3 -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium

cp .env.example .env
```

### Windows PowerShell

```powershell
cd instagram-reel-transcriber

py -m venv .venv
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
playwright install chromium

Copy-Item .env.example .env
```

## 1. Log into Instagram once

```bash
python instagram_transcriber.py login
```

A dedicated Chromium window opens. Log into Instagram normally, make sure your home feed loads, then return to Terminal and press Enter.

The persistent browser session lives in:

```text
.ig-browser-profile/
```

Do not share that folder because it contains your logged-in browser session.

## 2. Transcribe Reels

Example:

```bash
python instagram_transcriber.py sync dansugc --max-reels 10
```

Use the username with or without `@`.

Output:

```text
transcripts/
└── dansugc/
    ├── 2026-08-10_DABC123xyz.md
    └── 2026-08-12_DDEF456xyz.md
```

If the post date cannot be found, the filename falls back to:

```text
DABC123xyz.md
```

## Markdown format

Each file contains YAML metadata and the transcript:

```markdown
---
creator: "dansugc"
reel_id: "DABC123xyz"
reel_url: "https://www.instagram.com/reel/DABC123xyz/"
posted_at: "2026-08-10T15:22:10.000Z"
transcribed_at: "2026-08-18T10:30:00+00:00"
language: "en"
duration_seconds: 42.1
---

# Transcript

Full transcript here...
```

## Useful commands

### Latest 20 Reels

```bash
python instagram_transcriber.py sync dansugc --max-reels 20
```

### Reprocess existing Reel IDs

```bash
python instagram_transcriber.py sync dansugc --max-reels 10 --force
```

### Keep downloaded MP4s

By default downloaded media is temporary and deleted after transcription.

To keep it:

```bash
python instagram_transcriber.py sync dansugc --max-reels 3 --keep-media
```

Files are saved under:

```text
media/<username>/
```

### Choose a Whisper model

Default:

```env
WHISPER_MODEL=small
```

For faster transcription:

```env
WHISPER_MODEL=base
```

For higher accuracy but slower processing:

```env
WHISPER_MODEL=medium
```

Or override per run:

```bash
python instagram_transcriber.py sync dansugc --max-reels 5 --model base
```

## Deduplication

Processed Reel IDs are stored in:

```text
state.sqlite3
```

Run the same sync later and already-processed IDs are skipped.

Use `--force` to retranscribe them.

## If Instagram shows verification or a challenge

If Instagram displays a login challenge, CAPTCHA, verification screen, or rate-limit notice:

1. Stop the script.
2. Run `python instagram_transcriber.py login`.
3. Complete normal account verification manually.
4. Retry later, preferably with a small `--max-reels` value.

The script deliberately does not try to bypass Instagram's access controls.

## Recommended first test

```bash
python instagram_transcriber.py sync some_public_creator --max-reels 2
```

Start small before increasing the number of Reels.
