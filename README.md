# YouTube music bot for Telegram

Send the bot a song name and it finds the song on YouTube, downloads it with
[yt-dlp](https://github.com/yt-dlp/yt-dlp) and sends it back as an MP3 with a
title, artist and cover art.

- **Private chat:** send a song name or a YouTube link, then tap a result.
- **Inline mode:** in any chat, type `@YourBot song name` and pick a result.
  A "⏳ Downloading…" placeholder is posted and then replaced with the audio.
  Tracks that were downloaded before are sent right away.

## Setup

1. Install `ffmpeg` (`brew install ffmpeg` or `apt install ffmpeg`).
2. In [@BotFather](https://t.me/BotFather):
   - `/newbot` to get a token
   - `/setinline` to turn on inline mode (set a placeholder such as "song name…")
   - `/setinlinefeedback` → **Enabled**. The bot needs this to learn which inline
     result someone picked, so it can replace the placeholder with the audio.
3. (Recommended) Create a private channel, add the bot as an admin, and put the
   channel's ID in `CACHE_CHAT_ID`. Tracks get uploaded there once. Without this
   channel, inline mode uploads through the user's private chat with the bot,
   so each user has to press **Start** in the bot once.
4. Install and run:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # then fill in BOT_TOKEN
.venv/bin/python bot.py
```

Keep yt-dlp up to date (`pip install -U yt-dlp`). YouTube changes often, and
old versions of yt-dlp stop working.

## Tags & covers

After downloading, the bot works out the artist and title from the video,
removing noise like "(Official Video)" or "[Lyrics]", and looks the song up in
**iTunes**, then **Deezer**, then **MusicBrainz**. The first confident match
(same title, a shared artist name, length within 10 s) provides the title,
artist, album, album artist, year, genre, track number and a square cover of up
to 1000 px. These are written into the MP3 with mutagen.

If nothing matches (live versions, covers, remixes the databases don't have),
the MP3 gets the cleaned-up YouTube title and the video thumbnail cropped to a
square. Lookup providers live in `metadata.py` and follow the same plug-in
pattern as `sources.py`.

Tracks uploaded before this feature keep their old tags. Delete
`file_ids.json` to re-download them with the new tags.

## Adding a platform

Platforms live in `sources.py`. To add one, subclass `Source`, give it a short
`key` (such as `"sc"`) and a display `name`, implement `search`, `track_url` and
(optionally) `parse_link`, then add it to `SOURCES`. Downloads go through yt-dlp
using the track URL, so any site yt-dlp supports works without touching
`bot.py`. With more than one source, search results alternate between the
platforms.

## Notes

- Telegram bots can upload files up to 50 MB. `MAX_DURATION` (20 minutes by
  default) keeps files under that limit.
- `file_ids.json` stores which videos were already uploaded, so repeat requests
  don't download anything.
- Make sure you have the rights to download and share what you request.
