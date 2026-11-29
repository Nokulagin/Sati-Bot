"""The Navidrome library: folder names, reading and editing tags, target paths, moving and tidying files.

Everything here is blocking (file system and mutagen); the bot calls it from worker threads.
Layout: <base>/<folder>/<album artist>/(<year>) <album>/<NN>. <title>.<ext>
"""

import base64
import os
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

MUSIC_BASE_DIR = Path(os.getenv("MUSIC_BASE_DIR", "/var/navidrome/music"))

_ILLEGAL = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')

AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".mp4", ".aac", ".ogg", ".oga", ".opus", ".wav", ".wma", ".aiff", ".ape", ".wv"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
COVER_NAMES = {"cover", "folder", "front"}  # album art files Navidrome picks up from a folder
SIDECAR_EXTENSIONS = (".lrc", ".txt")  # per-track files (lyrics) that move with their track
EDIT_KEYS = ("title", "artist", "albumartist", "album", "date", "tracknumber", "discnumber", "genre")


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


def list_dirs(path: Path) -> list[Path]:
    return [path / name for name in list_folders(path)]


def list_audio(path: Path, recursive: bool = False) -> list[Path]:
    """Music files in ``path`` (and below it, with ``recursive``), sorted by path."""
    found = path.rglob("*") if recursive else path.iterdir()
    return sorted(
        (p for p in found if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS),
        key=lambda p: str(p).casefold(),
    )


def _open(path: Path, easy: bool):
    try:
        audio = mutagen.File(path, easy=easy)
    except mutagen.MutagenError as exc:
        raise NotAudio(str(exc)) from exc
    if audio is None:
        raise NotAudio("not a music file")
    return audio


def has_cover(path: Path) -> bool:
    audio = _open(path, easy=False)
    if isinstance(audio, FLAC):
        return bool(audio.pictures)
    tags = audio.tags
    if tags is None:
        return False
    if isinstance(tags, ID3):
        return bool(tags.getall("APIC"))
    if isinstance(audio, MP4):
        return "covr" in tags
    return "metadata_block_picture" in tags


def read_all(path: Path) -> dict[str, str]:
    """The editable tags of one file (empty string when unset), plus ``has_cover`` ("yes"/"")."""
    audio = _open(path, easy=True)
    values = {key: _first(audio.tags, key) for key in EDIT_KEYS}
    values["has_cover"] = "yes" if has_cover(path) else ""
    return values


def _save(audio) -> None:
    if isinstance(audio.tags, ID3) or type(audio.tags).__name__ == "EasyID3":
        audio.save(v2_version=3)  # ID3v2.3 is what most players read reliably (as metadata._write_tags)
    else:
        audio.save()


def write_tags(path: Path, changes: dict[str, str | None]) -> None:
    """Set (or, with None, delete) easy tags such as ``title`` or ``albumartist`` on any supported format."""
    audio = _open(path, easy=True)
    if audio.tags is None:
        audio.add_tags()
    for key, value in changes.items():
        if value is None:
            try:
                del audio.tags[key]
            except KeyError:
                pass
        else:
            audio.tags[key] = [value]
    _save(audio)


def _picture(jpeg: bytes) -> Picture:
    pic = Picture()
    pic.type = 3  # front cover
    pic.mime = "image/jpeg"
    pic.desc = "Cover"
    pic.data = jpeg
    return pic


def embed_cover(path: Path, jpeg: bytes) -> None:
    """Replace the file's embedded front cover with ``jpeg``."""
    audio = _open(path, easy=False)
    if isinstance(audio, FLAC):
        audio.clear_pictures()
        audio.add_picture(_picture(jpeg))
    elif isinstance(audio, MP4):
        if audio.tags is None:
            audio.add_tags()
        audio.tags["covr"] = [MP4Cover(jpeg, imageformat=MP4Cover.FORMAT_JPEG)]
    elif isinstance(audio, (OggVorbis, OggOpus)):
        audio.tags["metadata_block_picture"] = [base64.b64encode(_picture(jpeg).write()).decode("ascii")]
    elif audio.tags is None or isinstance(audio.tags, ID3):  # MP3, also WAV/AIFF with ID3
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("APIC")
        audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=jpeg))
    else:
        raise ValueError(f"cover not supported for {path.suffix.lower()} files")
    _save(audio)


def save_folder_cover(album_dir: Path, jpeg: bytes) -> None:
    """Write ``cover.jpg`` (Navidrome prefers it over embedded art) and drop other folder art that would compete."""
    for f in _folder_cover(album_dir):
        f.unlink()
    (album_dir / "cover.jpg").write_bytes(jpeg)


def _folder_cover(album_dir: Path) -> list[Path]:
    return [
        f for f in album_dir.iterdir()
        if f.is_file() and f.stem.lower() in COVER_NAMES and f.suffix.lower() in IMAGE_EXTENSIONS
    ]


@dataclass
class Clash:
    source: Path
    target: Path


def _sidecars(path: Path) -> list[Path]:
    return [s for ext in SIDECAR_EXTENSIONS if (s := path.with_suffix(ext)).is_file()]


def move_with_sidecars(path: Path, target: Path, overwrite: bool = False) -> None:
    """Move a track and its lyrics files; with ``overwrite`` the target's own sidecars go first."""
    if overwrite:
        for side in _sidecars(target):
            side.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    for side in _sidecars(path):
        shutil.move(str(side), str(target.with_suffix(side.suffix)))
    shutil.move(str(path), str(target))


def relocate(path: Path, base: Path, folder: str) -> Path | Clash | None:
    """Move a track to where its tags say it belongs: the new path, a Clash, or None if it's already there."""
    target = target_path(base, folder, read_tags(path), path.name)
    if target == path:
        return None
    if target.exists() and not (path.exists() and os.path.samefile(path, target)):
        return Clash(path, target)
    move_with_sidecars(path, target)
    return target


def tidy(dirs: Iterable[Path], root: Path, homes: dict[Path, Path] | None = None) -> tuple[list[Path], list[Path]]:
    """Remove folders the moved tracks left without music, walking up to (not including) ``root``.

    Folder art in such a folder moves to ``homes[folder]`` (where its tracks went) if that folder has
    no art yet, and is deleted otherwise. Returns (removed folders, folders kept for other files).
    """
    homes = homes or {}
    removed: list[Path] = []
    kept: list[Path] = []
    for start in sorted(set(dirs), key=lambda p: len(p.parts), reverse=True):  # deepest first
        cur = start
        while cur != root and cur.is_relative_to(root) and cur.is_dir():
            if list_audio(cur, recursive=True):
                break
            home = homes.get(cur)
            for art in _folder_cover(cur):
                if home and home.is_dir() and not _folder_cover(home):
                    shutil.move(str(art), str(home / art.name))
                else:
                    art.unlink()
            if any(cur.iterdir()):
                if cur not in kept:
                    kept.append(cur)
                break
            cur.rmdir()
            removed.append(cur)
            cur = cur.parent
    return removed, kept


def place(src: Path, dst: Path, overwrite: bool) -> bool:
    """Move ``src`` to ``dst``; returns False (leaving ``src``) if ``dst`` exists and ``overwrite`` is off."""
    if dst.exists() and not overwrite:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return True
