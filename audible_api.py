"""Audible access for the OrpheusDL module: library, chapters, licence, files.

Kept free of OrpheusDL imports so it can be tested on its own. Audible books
are encrypted (AAXC); they are decrypted with the key and IV from the licence
of the signed-in account, so only books in your own library can be fetched.

Context7: no entry for the `audible` package; API taken from the source of
mkb79/Audible v0.13.1 (auth.py, aescipher.py) and mkb79/audible-cli (models.py).
"""

from __future__ import annotations

import atexit
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

LIBRARY_RESPONSE_GROUPS = (
    "category_ladders,contributors,media,product_attrs,product_desc,product_extended_attrs,series"
)
IMAGE_SIZES = "500,1215"
# Same request headers as audible-cli; without them some licences are denied.
LICENSE_HEADERS = {
    "X-ADP-SW": "37801821",
    "X-ADP-Transport": "WIFI",
    "X-ADP-LTO": "120",
    "X-Device-Type-Id": "A2CZJZGLK2JJVM",
    "device_idiom": "phone",
}
DOWNLOAD_HEADERS = {"User-Agent": "Audible/671 CFNetwork/1240.0.4 Darwin/20.6.0"}
# A cached book unused this long is removed. Books whose chapters were partly skipped
# (already on disk) never reach "all chapters cut", so this is what clears them.
CACHE_MAX_AGE_SECONDS = 30 * 60

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
NON_BOOK_ROUTES = {"author", "series", "narrator", "podcast", "search"}


class AudibleError(Exception):
    """A book cannot be listed or fetched; the message is shown to the user."""


@dataclass
class Chapter:
    index: int  # 0-based
    title: str
    start_ms: int
    length_ms: int


@dataclass
class Book:
    asin: str
    title: str
    authors: List[str]
    narrators: List[str]
    publisher: Optional[str] = None
    release_date: Optional[str] = None  # YYYY-MM-DD
    cover_url: Optional[str] = None
    runtime_seconds: Optional[int] = None
    description: Optional[str] = None
    genres: Optional[List[str]] = None
    series: Optional[str] = None

    @property
    def release_year(self) -> int:
        if self.release_date and self.release_date[:4].isdigit():
            return int(self.release_date[:4])
        return 0


@dataclass
class License:
    url: str
    key: Optional[str]  # None for unencrypted (Mpeg) files
    iv: Optional[str]


def parse_asin(link: str) -> Optional[str]:
    """ASIN from an Audible link (product page, library, web player), else None."""
    parsed = urlparse(link.strip())
    for value in parse_qs(parsed.query).get("asin", []):
        if _ASIN_RE.match(value.upper()):
            return value.upper()
    segments = [s for s in parsed.path.split("/") if s]
    # Book pages end in the ASIN (/pd/<slug>/<ASIN>, /library/titles/<ASIN>);
    # author and series pages end in an ASIN of the author or series.
    if not segments or segments[0].lower() in NON_BOOK_ROUTES:
        return None
    last = segments[-1].upper()
    if _ASIN_RE.match(last) and any(c.isdigit() for c in last):
        return last
    return None


def _names(entries) -> List[str]:
    return [e["name"] for e in entries or [] if e.get("name")]


def _strip_html(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip() or None


def book_from_item(item: dict) -> Book:
    """Build a Book from an item of the library API."""
    images = item.get("product_images") or {}
    cover = images.get("1215") or images.get("500") or next(iter(images.values()), None)
    runtime_min = item.get("runtime_length_min")
    series = item.get("series") or []
    genres = [
        ladder["ladder"][-1]["name"]
        for ladder in item.get("category_ladders") or []
        if ladder.get("ladder")
    ]
    title = item.get("title") or item["asin"]
    if item.get("subtitle"):
        title = f"{title}: {item['subtitle']}"
    return Book(
        asin=item["asin"],
        title=title,
        authors=_names(item.get("authors")) or ["Unknown"],
        narrators=_names(item.get("narrators")),
        publisher=item.get("publisher_name"),
        release_date=item.get("release_date"),
        cover_url=cover,
        runtime_seconds=runtime_min * 60 if runtime_min else None,
        description=_strip_html(item.get("merchandising_summary")),
        genres=genres or None,
        series=series[0].get("title") if series else None,
    )


def chapters_from_metadata(metadata: dict) -> List[Chapter]:
    """Flat chapter list from content/{asin}/metadata (nested chapters flattened)."""
    info = (metadata.get("content_metadata") or {}).get("chapter_info") or {}
    flat: List[dict] = []

    def walk(entries):
        for entry in entries or []:
            flat.append(entry)
            walk(entry.get("chapters"))

    walk(info.get("chapters"))
    chapters = [
        Chapter(
            index=i,
            title=(c.get("title") or f"Chapter {i + 1}").strip(),
            start_ms=int(c["start_offset_ms"]),
            length_ms=int(c["length_ms"]),
        )
        for i, c in enumerate(flat)
    ]
    if not chapters:
        total = info.get("runtime_length_ms")
        if total:
            chapters = [Chapter(index=0, title="Full book", start_ms=0, length_ms=int(total))]
    return chapters


def license_from_response(response: dict, voucher: Optional[dict]) -> License:
    """Download URL plus key/IV from a licence response (voucher already decrypted)."""
    content = response.get("content_license") or {}
    if content.get("status_code") == "Denied":
        raise AudibleError(f"Audible denied the licence: {content.get('message', 'no reason given')}")
    metadata = content.get("content_metadata") or {}
    url = (metadata.get("content_url") or {}).get("offline_url")
    if not url:
        raise AudibleError("Audible returned no download link for this book.")
    drm = (metadata.get("content_reference") or {}).get("content_format", "")
    if voucher:
        return License(url=url, key=voucher["key"], iv=voucher["iv"])
    if drm.upper().startswith("MPEG") or content.get("drm_type") == "Mpeg":
        return License(url=url, key=None, iv=None)
    raise AudibleError("No decryption key in the licence for this book.")


class AudibleApi:
    """Thin wrapper over audible.Client with a per-session library cache."""

    def __init__(self, client, decrypt_voucher: Callable[[dict], dict]):
        self._client = client
        self._decrypt_voucher = decrypt_voucher
        self._library: Optional[List[Book]] = None
        self._books: Dict[str, Book] = {}
        self._chapters: Dict[str, List[Chapter]] = {}

    def library(self) -> List[Book]:
        if self._library is None:
            books, page = [], 1
            while True:
                resp = self._client.get(
                    "library",
                    num_results=1000,
                    page=page,
                    response_groups=LIBRARY_RESPONSE_GROUPS,
                    image_sizes=IMAGE_SIZES,
                    sort_by="-PurchaseDate",
                )
                items = resp.get("items") or []
                books.extend(book_from_item(i) for i in items)
                if len(items) < 1000:
                    break
                page += 1
            self._library = books
            self._books.update({b.asin: b for b in books})
        return self._library

    def search(self, query: str, limit: int) -> List[Book]:
        words = query.lower().split()
        hits = []
        for book in self.library():
            haystack = " ".join([book.title, *book.authors, *book.narrators, book.series or ""]).lower()
            if all(w in haystack for w in words):
                hits.append(book)
        return hits[:limit]

    def book(self, asin: str) -> Book:
        if asin not in self._books:
            from audible.exceptions import NotFoundError

            try:
                resp = self._client.get(
                    f"library/{asin}",
                    response_groups=LIBRARY_RESPONSE_GROUPS,
                    image_sizes=IMAGE_SIZES,
                )
            except NotFoundError:
                resp = {}
            item = resp.get("item")
            if not item:
                raise AudibleError(f"Book {asin} is not in your Audible library.")
            self._books[asin] = book_from_item(item)
        return self._books[asin]

    def chapters(self, asin: str) -> List[Chapter]:
        if asin not in self._chapters:
            metadata = self._client.get(
                f"content/{asin}/metadata",
                response_groups="chapter_info,content_reference",
                quality="High",
                drm_type="Adrm",
                chapter_titles_type="Flat",
            )
            chapters = chapters_from_metadata(metadata)
            if not chapters:
                raise AudibleError(f"Audible returned no chapters for {asin}.")
            self._chapters[asin] = chapters
        return self._chapters[asin]

    def license(self, asin: str) -> License:
        body = {
            "supported_drm_types": ["Mpeg", "Adrm"],
            "quality": "High",
            "consumption_type": "Download",
            "response_groups": "content_reference",
        }
        resp = self._client.post(f"content/{asin}/licenserequest", body=body, headers=LICENSE_HEADERS)
        content = resp.get("content_license") or {}
        voucher = None
        if content.get("status_code") != "Denied" and content.get("license_response"):
            voucher = self._decrypt_voucher(resp)
        return license_from_response(resp, voucher)


Runner = Callable[[List[str]], None]
Downloader = Callable[[str, str], None]


def run_ffmpeg(cmd: List[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()[-3:]
        raise AudibleError("ffmpeg failed: " + " | ".join(tail))


def download_file(url: str, target: str) -> None:
    import httpx  # dependency of the audible package

    part = target + ".part"
    with httpx.stream("GET", url, headers=DOWNLOAD_HEADERS, follow_redirects=True, timeout=60) as resp:
        resp.raise_for_status()
        with open(part, "wb") as fh:
            for chunk in resp.iter_bytes(1024 * 1024):
                fh.write(chunk)
    os.replace(part, target)


class ChapterCutter:
    """Fetches and decrypts a book once, then cuts chapters out of it as MP3.

    The decrypted book stays in the cache until every chapter of it was cut or it
    was not used for CACHE_MAX_AGE_SECONDS (checked on every cut).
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
        os.makedirs(self.cache_dir, exist_ok=True)
        self.remove_stale()
        # A book whose chapters were partly skipped is not "all cut"; never leave
        # a decrypted copy behind when the app ends.
        atexit.register(self.clear)

    def clear(self) -> None:
        for name in os.listdir(self.cache_dir):
            if name.endswith((".m4a", ".aaxc", ".src", ".part", ".mp3")):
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
        if os.path.isfile(book):
            os.utime(book, (self._now(), self._now()))  # in use: keep it out of remove_stale
            return book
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

    def cut(self, asin: str, chapter: Chapter, total: int, get_license: Callable[[], License]) -> str:
        """Return the path of a temporary MP3 with this chapter."""
        with self._lock(asin):
            book = self._ensure_book(asin, get_license)
            self.remove_stale()
            fd, out = tempfile.mkstemp(prefix=f"{asin}-{chapter.index + 1:03d}-", suffix=".mp3", dir=self.cache_dir)
            os.close(fd)
            try:
                self._run([
                    self.ffmpeg, "-y", "-v", "error",
                    "-ss", f"{chapter.start_ms / 1000:.3f}",
                    "-i", book,
                    "-t", f"{chapter.length_ms / 1000:.3f}",
                    "-map", "0:a", "-map_metadata", "-1",
                    "-c:a", "libmp3lame", "-b:a", self.bitrate,
                    out,
                ])
            except Exception:
                os.remove(out)
                raise
            done = self._done.setdefault(asin, set())
            done.add(chapter.index)
            if len(done) >= total:
                os.remove(book)
                self._done.pop(asin, None)
            return out
