"""Audible access for the OrpheusDL module: library, authors, chapters, licence, PDF.

Kept free of OrpheusDL imports so it can be tested on its own. Audible books
are encrypted (AAXC); they are decrypted with the key and IV from the licence
of the signed-in account, so only books in your own library can be fetched.
Files (download, decrypt, cut) live in cutter.py.

Context7: no entry for the `audible` package; API taken from the source of
mkb79/Audible v0.13.1 (auth.py, aescipher.py) and mkb79/audible-cli (models.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

LIBRARY_RESPONSE_GROUPS = (
    "category_ladders,contributors,media,pdf_url,product_attrs,product_desc,product_extended_attrs,series"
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
LIBRARY_ID = "library"  # artist id that stands for the whole library
NAME_ID_PREFIX = "name:"  # author id for authors without an ASIN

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
    author_ids: List[str] = field(default_factory=list)  # same order as authors
    has_pdf: bool = False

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


def author_id(entry: dict) -> str:
    """Author ASIN when Audible has one, else the name (some authors have no page)."""
    asin = (entry.get("asin") or "").strip()
    return asin or NAME_ID_PREFIX + entry["name"]


def parse_author_link(link: str) -> Optional[str]:
    """Artist id from a library or author link: whole library, ?author=<id> or /author/<slug>/<ASIN>."""
    parsed = urlparse(link.strip())
    segments = [s for s in parsed.path.split("/") if s]
    query = parse_qs(parsed.query)
    if segments[:2] == ["library", "titles"] and len(segments) == 2:
        return (query.get("author") or [LIBRARY_ID])[0]
    if segments and segments[0].lower() == "author":
        last = segments[-1].upper()
        if _ASIN_RE.match(last):
            return last
    return None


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
    named_authors = [a for a in item.get("authors") or [] if a.get("name")]
    return Book(
        asin=item["asin"],
        title=title,
        authors=[a["name"] for a in named_authors] or ["Unknown"],
        author_ids=[author_id(a) for a in named_authors],
        has_pdf=bool(item.get("pdf_url")),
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

    def authors(self, query: str, limit: int) -> List[Tuple[str, str, int]]:
        """(author id, name, number of own books) for authors whose name contains all words."""
        words = query.lower().split()
        found: Dict[str, Tuple[str, int]] = {}
        for book in self.library():
            for aid, name in zip(book.author_ids, book.authors):
                if all(w in name.lower() for w in words):
                    _, count = found.get(aid, (name, 0))
                    found[aid] = (name, count + 1)
        ranked = sorted(found.items(), key=lambda kv: (-kv[1][1], kv[1][0].lower()))
        return [(aid, name, count) for aid, (name, count) in ranked[:limit]]

    def books_by_author(self, author: str) -> Tuple[str, List[Book]]:
        """(display name, books) for an artist id: LIBRARY_ID, an author ASIN or name:<Name>."""
        books = self.library()
        if author == LIBRARY_ID:
            return "Audible library", books
        mine = [b for b in books if author in b.author_ids]
        if not mine:
            raise AudibleError(f"No books by author {author} in your Audible library.")
        name = mine[0].authors[mine[0].author_ids.index(author)]
        return name, mine

    def pdf_link(self, asin: str) -> Optional[str]:
        """Direct link to the companion PDF, or None.

        The companion-file page needs the signed-in device; it redirects to a
        time-limited file link that OrpheusDL can then fetch without login.
        """
        domain = self._client.auth.locale.domain
        resp = self._client.session.get(
            f"https://www.audible.{domain}/companion-file/{asin}", follow_redirects=False
        )
        if resp.status_code not in (301, 302, 303, 307, 308):
            return None
        location = resp.headers.get("location") or ""
        # Without a valid session Audible redirects to the sign-in page; that is no PDF.
        if not location.startswith("https://") or "signin" in location.lower():
            return None
        return location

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
