"""Filing music files into the Navidrome library: folder names, tag reading and target paths.

Everything here is blocking (file system and mutagen); the bot calls it from worker threads.
Layout: <base>/<folder>/<album artist>/(<year>) <album>/<NN>. <title>.<ext>
"""

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import mutagen

MUSIC_BASE_DIR = Path(os.getenv("MUSIC_BASE_DIR", "/var/navidrome/music"))

_ILLEGAL = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')


@dataclass
class SongTags:
    artist: str = ""  # album artist, else artist, else composer
    album: str = ""
    year: str = ""
    track: int | None = None
    disc: int | None = None
    title: str = ""


class NotAudio(ValueError):
    pass


def list_folders(base: Path) -> list[str]:
    """Non-hidden subfolders of ``base``, sorted; raises FileNotFoundError if ``base`` is missing."""
    return sorted((p.name for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")), key=str.casefold)


def valid_folder_name(name: str) -> str | None:
    """The cleaned folder name, or None if it isn't a safe single folder name."""
    name = name.strip()
    if not name or len(name) > 100 or name.startswith(".") or _ILLEGAL.search(name):
        return None
    return name


def safe_part(text: str, fallback: str) -> str:
    """One path component made from a tag value."""
    text = _ILLEGAL.sub("_", text or "")
    text = re.sub(r"\s+", " ", text).strip(" .")[:120].strip(" .")
    return text or fallback


def _first(tags, *keys: str) -> str:
    for key in keys:
        values = tags.get(key) if tags else None
        if values and str(values[0]).strip():
            return str(values[0]).strip()
    return ""


def _number(text: str) -> int | None:
    match = re.match(r"\s*(\d+)", text or "")
    return int(match.group(1)) if match else None


def read_tags(path: Path) -> SongTags:
    """Tags of one music file (mp3, flac, m4a, ogg, opus…); raises NotAudio if mutagen can't read it."""
    try:
        audio = mutagen.File(path, easy=True)
    except mutagen.MutagenError as exc:
        raise NotAudio(str(exc)) from exc
    if audio is None:
        raise NotAudio("not a music file")
    tags = audio.tags
    year = re.search(r"\d{4}", _first(tags, "date", "originaldate", "year"))
    return SongTags(
        artist=_first(tags, "albumartist", "album artist", "artist", "composer"),
        album=_first(tags, "album"),
        year=year.group(0) if year else "",
        track=_number(_first(tags, "tracknumber")),
        disc=_number(_first(tags, "discnumber")),
        title=_first(tags, "title"),
    )


def target_path(base: Path, folder: str, tags: SongTags, original_name: str) -> Path:
    root = base / folder
    artist = safe_part(tags.artist, "Unknown Artist")
    album = safe_part(tags.album, "Unknown Album")
    album_dir = f"({tags.year}) {album}" if tags.year else album
    original = Path(original_name)
    title = safe_part(tags.title or original.stem, "Untitled")
    prefix = ""
    if tags.track is not None:
        prefix = f"{tags.track:02d}. "
        if tags.disc and tags.disc > 1:
            prefix = f"{tags.disc}-{prefix}"
    name = f"{prefix}{title}"[:200] + original.suffix.lower()
    path = root / artist / album_dir / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"path escapes the library folder: {path}")
    return path


def place(src: Path, dst: Path, overwrite: bool) -> bool:
    """Move ``src`` to ``dst``; returns False (leaving ``src``) if ``dst`` exists and ``overwrite`` is off."""
    if dst.exists() and not overwrite:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return True
