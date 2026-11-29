# Music bot for Telegram

Send the bot a song name and it finds the song on YouTube (or SoundCloud),
downloads it with [yt-dlp](https://github.com/yt-dlp/yt-dlp) and sends it back
as an MP3 with a title, artist, album and cover art.

- **Private chat:** send a song name or a YouTube/SoundCloud link, then tap a result.
- **Albums:** tap **💿 Albums** under the results, use `/album artist album`, or
  paste a YouTube playlist, YouTube Music album or SoundCloud set link. The
  tracks arrive in groups of 10, sorted by track number.
- **Links in inline mode:** paste a YouTube, YouTube Music or SoundCloud track
  link after `@YourBot` to get that exact track. Paste a playlist, YouTube Music
  album or SoundCloud set link to get a single "📃" result: picking it posts a
  card, and the tracks are sent to your private chat with the bot (inline
  results can post only one message).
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

### With Docker

```bash
cp .env.example .env        # fill in BOT_TOKEN (and ideally CACHE_CHAT_ID)
docker compose up -d --build
docker compose logs -f      # live logs
```

- The container restarts automatically, including after a server reboot.
- **Every start updates yt-dlp**, so `docker compose restart` is also the update.
  A weekly cron job keeps it current:
  `0 4 * * 1 cd /path/to/sati-bot && docker compose restart`
- `file_ids.json` lives in the `bot-data` volume and survives rebuilds. To bring
  over an existing one: `docker compose cp file_ids.json bot:/data/`, then
  `docker compose restart`.
- After changing the code: `docker compose up -d --build`.
- Only one copy of the bot may run at a time, so stop any other copy first.

## Tags & covers

After downloading, the bot works out the artist and title from the video,
removing noise like "(Official Video)" or "[Lyrics]", and looks the song up in
**Genius**, then **iTunes**, **Deezer**, **Last.fm** and **MusicBrainz**, in that
order. Genius and Last.fm need their optional keys (`GENIUS_ACCESS_TOKEN`,
`LASTFM_API_KEY`) and are skipped without them. The first confident match
(same title, a shared artist name, and a length within 10 s when the provider knows the length) provides the title,
artist, album, album artist, year, genre, track number and a square cover of up
to 1000 px. These are written into the MP3 with mutagen. Genius's fields win;
whatever Genius lacks is filled in from the next matching provider. The Genius
artist is the credit's own-script name (e.g. 米津玄師). Tracks picked from iTunes
or Deezer search results or from an album keep their iTunes/Deezer tags.

**Japanese (and mixed-script) titles:** uploads like `YOASOBI「群青」Official
Music Video` are understood: the title is taken from inside 「」. Titles are
compared in several forms: the original, bracketed alternatives, parts around
`・` or `/`, and a romanized version made with pykakasi (群青 → gunjou, with long
vowels folded so it also matches "Gunjo"). A Japanese upload therefore matches
the romanized/English iTunes title, and gets tagged with it. "English Ver.",
"TV size" and "off vocal" count as separate recordings.

**Track name language rule:** a title written entirely in one language is kept
as it is (`夜に駆ける`, `Racing Into The Night`). A title mixing Japanese and
Latin text becomes English: its English alternative is used when it has one
(`ハルジオン・Halzion` → `Halzion`), and otherwise the Japanese part is romanized
(`恋はDOMINO!` → `Koi wa DOMINO!`). Version labels like "(TV size)" are kept,
and don't count when deciding.

**Album tracks under a translated name:** if an album lists a track by its
English name but the upload only uses the Japanese one, no title will match. As
a last resort, the bot accepts an upload by the same artist that is within 3 s
of the album track's length and isn't a live/remix/cover version. This only
applies to tracks from YouTube's search for that track's name, and each upload
is used for only one track of the album.

If nothing matches (live versions, covers, remixes the databases don't have),
the MP3 gets the cleaned-up YouTube title and the video thumbnail cropped to a
square. Lookup providers live in `metadata.py` and follow the same plug-in
pattern as `sources.py`.

Tracks uploaded before this feature keep their old tags. Delete
`file_ids.json` to re-download them with the new tags.

## Search

Song searches (private chat and inline) run one search round. **iTunes, Deezer
and YouTube are searched at the same time**, and the bot waits at most 8 s for
them. SoundCloud is searched only when YouTube fails, is late or finds nothing.
An upload that is the same recording as a catalog song is folded into that
song, so it appears once. Other uploads are listed on their own, which is how
YouTube-only songs show up. Catalog results keep their clean title, artist and
length, labelled "iTunes" or "Deezer".

Noise such as `lyrics`, `HD`, `(Official Video)`, `текст` and a trailing
`official video` is removed from the query before any service searches it.
Version words such as `remix`, `live` and `cover` stay in the search, and
asking for one counts as a request for that version. Cyrillic and Latin
spellings match, so `Пекарня` and `Pekarnya` are treated as the same word.

When you pick a catalog track, the bot first looks up the track's original name:
the artist and title in the song's own language and script. It asks iTunes's
Japanese store and, if `GENIUS_ACCESS_TOKEN` is set, Genius. It then searches
YouTube with that name, so `Gunjou` is searched as `群青`. Next, it tries the
uploads it already matched to that song during the search, then searches by the
catalog's artist and title. If none of these work, it searches YouTube and
SoundCloud with your query and shows those uploads as a list, best first. It
downloads nothing until you tap one. In inline mode, the bot shows an error with
a "Show uploads" button instead. The file is tagged with the catalog's data:
album, track number, year, genre and cover. The original-name lookup adds well
under a second to a catalog pick's first download. It is skipped when the catalog
title is already in its own script. Album downloads are unchanged.

If a service fails or is late, the others' results are still shown. Only when
every service fails does the reply say "😕 Nothing found … — the music services
didn't answer. Try again in a minute." Lists take about 1–2 s longer than
before, because YouTube is now part of the first round.

**Automatic pick (private chat):** when a song name is sent, the bot downloads
the best result straight away if it's sure. That means every word typed is in
the result's artist + title, the song title itself was typed, it's the version
asked for (no live/remix unless requested), and no other artist's result fits
too. `queen bohemian rhapsody` downloads immediately; `bohemian rhapsody`
(Queen or Panic! At The Disco?) or just `daft punk` shows the list. A picked
track gets a **🔎 Other results** button in case it's the wrong one. If the
upload can't be found, the list is shown instead of an error. Inline mode
always shows a list, which is how Telegram's inline mode works.

## Sources and fallback

**YouTube is the main source, and SoundCloud is the fallback:**
- Search shows YouTube results. SoundCloud results (labelled "SoundCloud")
  appear only when YouTube finds nothing or its search fails.
- If a track can't be downloaded (YouTube refuses it, or a SoundCloud upload is
  DRM-protected or only a 30-second preview), the bot looks for another upload
  of the same song, first on the other source and then on the same one, and
  sends that instead. A candidate must have the same title, share an artist
  name, and be within 10 s or 8 % of the length. Re-uploads are fine; the tags
  come from the music databases either way.
- Protected tracks are never decrypted; the bot only picks a different,
  unprotected upload.

Deezer is used only for tag lookup. Its full tracks are encrypted, so it isn't
a download source.

## Albums

Album search and track lists come from iTunes and Deezer (clean titles,
disc/track numbers, cover). Deezer is also searched by artist and album, so new
releases are found. Each album's tracks are tagged with its own catalog's data.
The audio for each track is matched on YouTube, then SoundCloud. Every track is
tagged with the album's data, so the files sort correctly in any player. Tracks
that can't be found are listed at the end.

For pasted playlists/sets, each track is tagged by the normal lookup. The
tracks are sorted by track number only when all of them came out tagged with
the same album; otherwise they keep the playlist order.

Albums are limited to `MAX_ALBUM_TRACKS` (40 by default), and each user can run
one album at a time. Albums downloaded before are re-sent from the cache.

**Albums in inline mode:** every inline search shows up to 3 matching albums
above the tracks (first page only; both searches run in parallel). An inline
result can post only one message, so picking an album posts an album card in
the chat (cover, year, track list) and sends the tracks to your private chat
with the bot. The card then shows how many were sent. Anyone who has never
pressed Start in the bot gets a note on the card asking them to.

## Users & roles

Everyone who uses the bot is stored in an SQLite database (`USERS_DB`, `users.db` by default;
in Docker it lives in the `bot-data` volume). The `users` table holds the Telegram user id, the
username, the role (`admin` or `user`) and two counters: `download_track_count` and
`download_album_count`. A track counts once it has actually been delivered. A downloaded album
or playlist adds 1 to the album counter and the number of tracks sent to the track counter.

Admins can change roles with `/grand <user id> <admin|user>`. Admin commands don't answer
non-admins at all; such attempts are logged. The owner's id (`ADMINS` in `users.py`) is made
admin again on every start.

Downloads are served first-in-first-out across all users, `MAX_CONCURRENT_DOWNLOADS` at a time.
An album is queued as all of its tracks at once, so a track requested after an album is
downloaded after that album's tracks.

## Library upload (admins)

Admins can put music files straight into the Navidrome library (`MUSIC_BASE_DIR`,
`/var/navidrome/music` by default):

1. `/folder` lists the folders in the library and shows them as buttons. Send a folder name to
   choose it; a new name creates the folder. The choice is remembered until the next `/folder`.
2. `/add`, then send the music files (as audio or as files).
3. `/save` files each one by its own tags:
   `<folder>/<album artist>/(<year>) <album>/<NN>. <title>.<ext>`.
   Album artist falls back to artist, then composer, then "Unknown Artist"; a missing album
   becomes "Unknown Album"; without a year the album folder is just the album name; without a
   track number the file is just the title. Tracks on disc 2 and later are named `2-03. Title`.
   If a file is already there, the bot asks whether to overwrite or skip it.

Telegram doesn't let bots download files over 20 MB, so bigger files are refused when sent.
These commands don't answer non-admins; attempts are logged.

With Docker, the library is mounted into the container at the same path (see `compose.yaml`).
The container runs as user `bot` (uid 1000), which must be able to write there, for example
`sudo chown -R 1000 /var/navidrome/music`, or give the group write access.

## Editing tags (admins)

`/edit` browses the folder chosen with `/folder`: pick an artist, an album, then a song. The song
card shows its tags and has a button per field: Title, Artist, Album artist, Album, Year,
Track №, Genre and Cover.

- Send the new value after picking a field; `-` clears it (not for Title). Year must be 4
  digits, Track № a number like `3` or `3/12`.
- For Artist, Album artist, Album, Year, Genre and Cover the bot asks where to apply it:
  **This song**, **Whole album** (the files in the song's album folder) or **All by artist**
  (every file in the artist's folder). Title and Track № change only the one song.
- **Cover:** the bot looks the album up at iTunes, Deezer, MusicBrainz (Cover Art Archive) and,
  with `LASTFM_API_KEY`, Last.fm, and shows the images it found to pick from. You can also send
  your own: a square JPEG or PNG of at least 1000×1000 px, ideally as a file (photos are
  compressed by Telegram). Covers are cropped to a square of at most 1000 px. For a whole album
  or artist the cover is embedded in every song and also saved as `cover.jpg` in each album
  folder, because Navidrome prefers that file to embedded art.
- **Files follow their tags:** after a change that affects the path
  (`<folder>/<album artist>/(<year>) <album>/<NN>. <title>.<ext>`), each file moves to its new
  place, with its `.lrc`/`.txt` lyrics. Folders left without music are removed, and their cover
  image moves to the album's new folder. Folders that still hold other files are kept and
  listed in the summary.
- If another file already has the new path, the bot asks: **Overwrite** it, or **Keep here**
  (the song's tags still change but it stays where it is).

## Adding a platform

Platforms live in `sources.py`. To add one, subclass `Source`, give it a short
`key` (such as `"sc"`), a display `name` and yt-dlp's `ie_key`, implement
`search` and `track_url`, and optionally `parse_link`/`parse_collection`.
Then add it to `SOURCES`. The order of `SOURCES` is the fallback priority.
Downloads go through yt-dlp using the track URL, so any site yt-dlp supports
works without touching `bot.py`.

## Notes

- Telegram bots can upload files up to 50 MB. `MAX_DURATION` (20 minutes by
  default) keeps files under that limit.
- `file_ids.json` stores which videos were already uploaded, so repeat requests
  don't download anything.
- Make sure you have the rights to download and share what you request.
