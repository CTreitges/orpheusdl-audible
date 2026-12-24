"""Files for the Audible module: download, decrypt, cut chapters (MP3) or keep the whole book (M4B).

A book is downloaded and decrypted once into a cache folder; chapters or the whole
book are then written as temporary files that OrpheusDL moves into the album folder.
"""

from __future__ import annotations

import atexit
import os
import re
import subprocess
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Set

from .audible_api import AudibleError, Chapter, License

DOWNLOAD_HEADERS = {"User-Agent": "Audible/671 CFNetwork/1240.0.4 Darwin/20.6.0"}
# A cached book unused this long is removed. Books whose chapters were partly skipped
# (already on disk) never reach "all chapters cut", so this is what clears them.
CACHE_MAX_AGE_SECONDS = 30 * 60
# OrpheusDL deletes downloaded files under 100 KB as broken (music_downloader.py);
# very short chapters ("Dedication") are padded with empty tag space above that.
CORE_MIN_FILE_BYTES = 100 * 1024
PAD_MARGIN_BYTES = 4 * 1024
# Audible's chapter times and the audio differ slightly; more missing than this is a
# broken book. Half the chapter at most, so that a missing short chapter counts too.
MAX_MISSING_SECONDS = 5.0
# Shorter than a few audio frames: ffmpeg may write nothing at all.
MIN_CHECKED_SECONDS = 0.1

# Runs ffmpeg and returns its log (stderr), which ends with the written "time=…" (-stats).
Runner = Callable[[List[str]], str]
Downloader = Callable[[str, str], None]


def run_ffmpeg(cmd: List[str]) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        # Progress lines (-stats) would push the actual cause out of the message.
        lines = [line for line in (result.stderr or "").strip().splitlines() if "time=" not in line]
        tail = lines[-3:]
        raise AudibleError("ffmpeg failed: " + " | ".join(tail))
    return result.stderr or ""


def written_seconds(ffmpeg_log: str) -> float:
    """Length of the file ffmpeg wrote; 0 if it wrote no audio ("time=N/A")."""
    times = re.findall(r"\btime=(\S+)", ffmpeg_log)
    match = re.fullmatch(r"(\d+):(\d+):(\d+(?:\.\d+)?)", times[-1]) if times else None
    if not match:
        return 0.0
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def check_complete(what: str, expected: float, ffmpeg_log: str) -> None:
    """ffmpeg exits with 0 even if the book ends before or inside the chapter."""
    written = written_seconds(ffmpeg_log)
    if expected >= MIN_CHECKED_SECONDS and expected - written > min(MAX_MISSING_SECONDS, expected / 2):
        # No colon: OrpheusDL only shows what follows the last one.
        raise AudibleError(f"{what} is incomplete, only {written:.0f} of {expected:.0f} seconds are there")


def download_file(url: str, target: str) -> None:
    import httpx  # dependency of the audible package

    part = target + ".part"
    with httpx.stream("GET", url, headers=DOWNLOAD_HEADERS, follow_redirects=True, timeout=60) as resp:
        resp.raise_for_status()
        with open(part, "wb") as fh:
            for chunk in resp.iter_bytes(1024 * 1024):
                fh.write(chunk)
    os.replace(part, target)


def pad_mp3_to_min_size(path: str, min_bytes: int = CORE_MIN_FILE_BYTES) -> None:
    """Grow a short MP3 past OrpheusDL's size check with ID3 padding (no audio change)."""
    size = os.path.getsize(path)
    if size >= min_bytes:
        return
    from mutagen.id3 import ID3  # bundled with OrpheusDL

    needed = min_bytes - size + PAD_MARGIN_BYTES
    ID3().save(path, padding=lambda info: needed)


def _ffmeta_escape(text: str) -> str:
    for ch in ("\\", "=", ";", "#", "\n"):
        text = text.replace(ch, "\\" + ch)
    return text


def chapters_ffmetadata(title: str, chapters: List[Chapter]) -> str:
    """ffmpeg metadata file with one chapter mark per Audible chapter (milliseconds)."""
    lines = [";FFMETADATA1", f"title={_ffmeta_escape(title)}"]
    for c in chapters:
        lines += [
            "[CHAPTER]", "TIMEBASE=1/1000",
            f"START={c.start_ms}", f"END={c.start_ms + c.length_ms}",
            f"title={_ffmeta_escape(c.title)}",
        ]
    return "\n".join(lines) + "\n"


class ChapterCutter:
    """Fetches and decrypts a book once, then writes chapters (MP3) or the whole book (M4B).

    The decrypted book stays in the cache until every chapter of it was cut, it was
    not used for CACHE_MAX_AGE_SECONDS (checked on every cut) or the app ends.
    """

    def __init__(
        self,
        ffmpeg: str = "ffmpeg",
        bitrate: str = "128k",
        cache_dir: Optional[str] = None,
        runner: Runner = run_ffmpeg,
        downloader: Downloader = download_file,
        now: Callable[[], float] = time.time,
    ):
        self.ffmpeg = ffmpeg
        self.bitrate = bitrate
        self.cache_dir = cache_dir or os.path.join(tempfile.gettempdir(), "orpheusdl-audible")
        self._run = runner
        self._download = downloader
        self._now = now
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._done: Dict[str, set] = {}
        self._rejected_at: Dict[str, float] = {}
        self._refetch: Set[str] = set()
        os.makedirs(self.cache_dir, exist_ok=True)
        self.remove_stale()
        # A book whose chapters were partly skipped is not "all cut"; never leave
        # a decrypted copy behind when the app ends.
        atexit.register(self.clear)

    def clear(self) -> None:
        for name in os.listdir(self.cache_dir):
            if name.endswith((".m4a", ".aaxc", ".src", ".part", ".mp3", ".txt")):
                try:
                    os.remove(os.path.join(self.cache_dir, name))
                except OSError:
                    pass

    def remove_stale(self) -> None:
        for name in os.listdir(self.cache_dir):
            path = os.path.join(self.cache_dir, name)
            try:
                if os.path.isfile(path) and self._now() - os.path.getmtime(path) > CACHE_MAX_AGE_SECONDS:
                    os.remove(path)
            except OSError:
                pass  # in use by another download or already gone

    def _lock(self, asin: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(asin, threading.Lock())

    def book_path(self, asin: str) -> str:
        return os.path.join(self.cache_dir, f"{asin}.m4a")

    def _ensure_book(self, asin: str, get_license: Callable[[], License]) -> str:
        book = self.book_path(asin)
        if os.path.isfile(book) and asin not in self._refetch:
            os.utime(book, (self._now(), self._now()))  # in use: keep it out of remove_stale
            return book
        self._refetch.discard(asin)  # one attempt; if it fails, the old copy stays
        lic = get_license()
        raw = os.path.join(self.cache_dir, f"{asin}.aaxc" if lic.key else f"{asin}.src")
        try:
            self._download(lic.url, raw)
            cmd = [self.ffmpeg, "-y", "-v", "error"]
            if lic.key:
                cmd += ["-audible_key", lic.key, "-audible_iv", lic.iv]
            # Decrypt without re-encoding; chapters are encoded to MP3 later.
            cmd += ["-i", raw, "-map", "0:a", "-c", "copy", "-f", "mp4", book + ".part"]
            self._run(cmd)
            os.replace(book + ".part", book)
        finally:
            for leftover in (raw, raw + ".part", book + ".part"):
                if os.path.isfile(leftover):
                    os.remove(leftover)
        os.utime(book, (self._now(), self._now()))
        return book

    def _temp_file(self, prefix: str, suffix: str) -> str:
        fd, out = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=self.cache_dir)
        os.close(fd)
        return out

    def _reject_book(self, asin: str) -> None:
        """Let the next chapter or retry replace a book that could not be cut.

        Only once per CACHE_MAX_AGE_SECONDS, and the old copy stays until the new one is
        complete: otherwise every missing chapter could download the whole book again.
        """
        now = self._now()
        if now - self._rejected_at.get(asin, float("-inf")) > CACHE_MAX_AGE_SECONDS:
            self._rejected_at[asin] = now
            self._refetch.add(asin)

    def _finish(self, asin: str, index, total: int) -> None:
        done = self._done.setdefault(asin, set())
        done.add(index)
        if len(done) >= total:
            os.remove(self.book_path(asin))
            self._done.pop(asin, None)
            self._rejected_at.pop(asin, None)
            self._refetch.discard(asin)

    def cut(self, asin: str, chapter: Chapter, total: int, get_license: Callable[[], License]) -> str:
        """Return the path of a temporary MP3 with this chapter."""
        with self._lock(asin):
            book = self._ensure_book(asin, get_license)
            self.remove_stale()
            out = self._temp_file(f"{asin}-{chapter.index + 1:03d}-", ".mp3")
            try:
                log = self._run([
                    self.ffmpeg, "-y", "-v", "error", "-stats",
                    "-ss", f"{chapter.start_ms / 1000:.3f}",
                    "-i", book,
                    "-t", f"{chapter.length_ms / 1000:.3f}",
                    "-map", "0:a", "-map_metadata", "-1",
                    "-c:a", "libmp3lame", "-b:a", self.bitrate,
                    out,
                ])
                # Before padding: that would make even an empty file look complete.
                check_complete(f"Chapter {chapter.index + 1}", chapter.length_ms / 1000, log)
                pad_mp3_to_min_size(out)
            except Exception as e:
                os.remove(out)
                if isinstance(e, AudibleError):  # too short or unreadable for ffmpeg
                    self._reject_book(asin)
                raise
            self._finish(asin, chapter.index, total)
            return out

    def whole_book(self, asin: str, title: str, chapters: List[Chapter], get_license: Callable[[], License]) -> str:
        """Return the path of a temporary M4B-style .m4a: the whole book, not re-encoded, with chapter marks."""
        with self._lock(asin):
            book = self._ensure_book(asin, get_license)
            self.remove_stale()
            meta = self._temp_file(f"{asin}-chapters-", ".txt")
            out = self._temp_file(f"{asin}-book-", ".m4a")
            try:
                with open(meta, "w", encoding="utf-8") as fh:
                    fh.write(chapters_ffmetadata(title, chapters))
                log = self._run([
                    self.ffmpeg, "-y", "-v", "error", "-stats",
                    "-i", book, "-i", meta,
                    "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1",
                    "-c", "copy", "-f", "mp4", out,
                ])
                if chapters:
                    end_ms = max(c.start_ms + c.length_ms for c in chapters)
                    check_complete("Book", end_ms / 1000, log)
            except Exception as e:
                os.remove(out)
                if isinstance(e, AudibleError):
                    self._reject_book(asin)
                raise
            finally:
                os.remove(meta)
            self._finish(asin, "book", 1)
            return out
