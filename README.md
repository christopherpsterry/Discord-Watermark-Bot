# Watermark Discord Bot (Python, discord.py 2.6.4)

This is a custom Discord bot that applies a subtle, repeated watermark directly over images.

The watermark uses a Discord user's avatar + username-style text, supports image attachments and image URLs, and runs in-memory (no image files are written to disk).

## Features

- `/watermark` slash command:
  - input from `image` attachment or `url`
  - optional `brand_user` for avatar/name branding
  - optional custom text
  - opacity and density controls
- `Watermark Message Image` message context menu command:
  - right-click any message, apply watermark from its attachment or URL
- `/bunny` slash command:
  - fetches a random bunny GIF from `bunnies.io`
- No local image persistence:
  - all processing uses memory buffers (`BytesIO`)
  - nothing is saved as temporary files

## Requirements

- Python 3.10+
- `pip`

## Setup

1. Create and activate a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Create `.env` from `.env.example` and set your bot token:

```bash
cp .env.example .env
```

4. Edit `.env`:

```dotenv
DISCORD_TOKEN=your_real_token
# TEST_GUILD_ID=123456789012345678
```

5. Run:

```bash
python bot.py
```
