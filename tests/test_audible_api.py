import os
import shutil
import subprocess

import pytest

from audiblebooks.audible_api import (
    AudibleApi, AudibleError, Chapter, License,
    book_from_item, chapters_from_metadata, license_from_response, parse_asin,
)
from audiblebooks.cutter import CACHE_MAX_AGE_SECONDS, ChapterCutter, run_ffmpeg


# --- parse_asin --------------------------------------------------------------

@pytest.mark.parametrize("link, asin", [
    ("https://www.audible.de/pd/Der-Hobbit-Hoerbuch/B004V0JJZS?qid=1&ref=a", "B004V0JJZS"),
    ("https://www.audible.com/pd/B0C1234567", "B0C1234567"),
    ("https://www.audible.de/library/titles/3844907516/", "3844907516"),
    ("https://www.audible.de/webplayer?asin=b0c1234567&contentDeliveryType=x", "B0C1234567"),
])
def test_parse_asin_finds_asin(link, asin):
    assert parse_asin(link) == asin


def test_parse_asin_accepts_lower_case_book_links():
    assert parse_asin("https://www.audible.de/pd/der-hobbit/b004v0jjzs") == "B004V0JJZS"


@pytest.mark.parametrize("link", [
    "https://www.audible.de/author/J-R-R-Tolkien/B000APZOQA",
    "https://www.audible.de/series/Mittelerde/B0D1234567",
    "https://www.audible.de/library/titles",
    "https://www.audible.de/pd/Hoerbuchxyz",
    "https://www.audible.de/pd/B004V0JJZ",
])
def test_parse_asin_rejects_links_without_asin(link):
    assert parse_asin(link) is None


# --- book_from_item ----------------------------------------------------------

def test_book_from_item_maps_fields():
    item = {
        "asin": "B004V0JJZS", "title": "Der Hobbit", "subtitle": "Hinfahrt",
        "authors": [{"name": "J. R. R. Tolkien"}], "narrators": [{"name": "Gert Heidenreich"}, {}],
        "publisher_name": "Der Hörverlag", "release_date": "2011-03-14",
        "product_images": {"500": "small.jpg", "1215": "big.jpg"}, "runtime_length_min": 600,
        "merchandising_summary": "<p>Bilbo  <b>reist</b></p>",
        "category_ladders": [{"ladder": [{"name": "Fantasy"}, {"name": "Epische Fantasy"}]}],
        "series": [{"title": "Mittelerde", "sequence": "1"}],
    }
    book = book_from_item(item)
    assert book.title == "Der Hobbit: Hinfahrt"
    assert book.authors == ["J. R. R. Tolkien"]
    assert book.narrators == ["Gert Heidenreich"]
    assert book.cover_url == "big.jpg"
    assert book.runtime_seconds == 36000
    assert book.description == "Bilbo reist"
    assert book.genres == ["Epische Fantasy"]
    assert book.series == "Mittelerde"
    assert book.release_year == 2011


def test_book_from_item_minimal_item():
    book = book_from_item({"asin": "B000000001"})
    assert book.title == "B000000001"
    assert book.authors == ["Unknown"]
    assert book.cover_url is None and book.runtime_seconds is None and book.release_year == 0


# --- chapters_from_metadata --------------------------------------------------

def _meta(chapters=None, runtime=None):
    info = {}
    if chapters is not None:
        info["chapters"] = chapters
    if runtime is not None:
        info["runtime_length_ms"] = runtime
    return {"content_metadata": {"chapter_info": info}}


def test_chapters_are_flattened_in_order():
    meta = _meta([
        {"title": "Teil 1", "start_offset_ms": 0, "length_ms": 1000, "chapters": [
            {"title": "Kapitel 1", "start_offset_ms": 1000, "length_ms": 2000},
        ]},
        {"title": " Teil 2 ", "start_offset_ms": 3000, "length_ms": 500},
    ])
    chapters = chapters_from_metadata(meta)
    assert [(c.index, c.title, c.start_ms, c.length_ms) for c in chapters] == [
        (0, "Teil 1", 0, 1000), (1, "Kapitel 1", 1000, 2000), (2, "Teil 2", 3000, 500),
    ]


def test_chapters_fall_back_to_whole_book_or_empty():
    assert chapters_from_metadata(_meta([], runtime=5000)) == [Chapter(0, "Full book", 0, 5000)]
    assert chapters_from_metadata({}) == []


# --- license_from_response ---------------------------------------------------

def _lr(status="Granted", url="https://cdn/x.aaxc", fmt="AAX_44_128", voucher=True):
    content = {"status_code": status, "message": "not owned",
               "content_metadata": {"content_reference": {"content_format": fmt}}}
    if url:
        content["content_metadata"]["content_url"] = {"offline_url": url}
    if voucher:
        content["license_response"] = "encrypted"
    return {"content_license": content}


def test_license_with_voucher_has_key_and_iv():
    lic = license_from_response(_lr(), {"key": "k1", "iv": "i1"})
    assert lic == License(url="https://cdn/x.aaxc", key="k1", iv="i1")


def test_license_mpeg_without_voucher_is_unencrypted():
    lic = license_from_response(_lr(fmt="MPEG", voucher=False), None)
    assert lic.key is None and lic.iv is None


@pytest.mark.parametrize("response, message", [
    (_lr(status="Denied"), "denied"),
    (_lr(url=None), "no download link"),
    (_lr(voucher=False), "No decryption key"),
])
def test_license_errors(response, message):
    with pytest.raises(AudibleError, match=message):
        license_from_response(response, None)


# --- AudibleApi --------------------------------------------------------------

class FakeClient:
    def __init__(self, pages=None, items=None, metadata=None, license_response=None):
        self.pages = pages or []
        self.items = items or {}
        self.metadata = metadata or {}
        self.license_response = license_response
        self.calls = []

    def get(self, path, **params):
        self.calls.append((path, params))
        if path == "library":
            page = params["page"]
            return {"items": self.pages[page - 1] if page <= len(self.pages) else []}
        if path.startswith("library/"):
            return {"item": self.items.get(path.split("/")[1])}
        if path.endswith("/metadata"):
            return self.metadata
        raise AssertionError(path)

    def post(self, path, body, **kwargs):
        self.calls.append((path, body))
        return self.license_response


def _item(asin, title, author="A", narrator="N"):
    return {"asin": asin, "title": title, "authors": [{"name": author}], "narrators": [{"name": narrator}]}


def test_library_reads_all_pages_once():
    page1 = [_item(f"B{i:09d}", f"Book {i}") for i in range(1000)]
    client = FakeClient(pages=[page1, [_item("B999999999", "Last")]])
    api = AudibleApi(client, decrypt_voucher=None)
    assert len(api.library()) == 1001
    assert len(api.library()) == 1001
    assert [c[1]["page"] for c in client.calls] == [1, 2]
    assert api.book("B999999999").title == "Last"  # served from the library cache
    assert len(client.calls) == 2


def test_search_matches_all_words_over_title_author_narrator():
    client = FakeClient(pages=[[
        _item("B000000001", "Der Hobbit", author="Tolkien", narrator="Heidenreich"),
        _item("B000000002", "Der Herr der Ringe", author="Tolkien"),
        _item("B000000003", "Momo", author="Ende"),
    ]])
    api = AudibleApi(client, decrypt_voucher=None)
    assert [b.asin for b in api.search("tolkien HOBBIT", 10)] == ["B000000001"]
    assert [b.asin for b in api.search("heidenreich", 10)] == ["B000000001"]
    assert [b.asin for b in api.search("tolkien", 1)] == ["B000000001"]


def test_book_not_in_library_raises():
    api = AudibleApi(FakeClient(), decrypt_voucher=None)
    with pytest.raises(AudibleError, match="not in your Audible library"):
        api.book("B000000009")


def test_book_not_in_library_404_gives_the_same_message():
    import httpx
    from audible.exceptions import NotFoundError

    class NotFoundClient(FakeClient):
        def get(self, path, **params):
            raise NotFoundError(httpx.Response(404), {"message": "Requested product not found"})

    with pytest.raises(AudibleError, match="not in your Audible library"):
        AudibleApi(NotFoundClient(), decrypt_voucher=None).book("B000000009")


def test_clear_removes_cached_books_at_exit(tmp_path):
    """Regression (review): a book with skipped chapters stayed when the module was not used again."""
    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=Recorder(), downloader=_fake_download)
    cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 5, lambda: License("u", "K", "I"))
    assert os.path.isfile(cutter.book_path("B000000001"))
    cutter.clear()
    assert os.listdir(tmp_path) == []


def test_chapters_are_cached_and_empty_raises():
    client = FakeClient(metadata=_meta([{"title": "A", "start_offset_ms": 0, "length_ms": 10}]))
    api = AudibleApi(client, decrypt_voucher=None)
    assert len(api.chapters("B000000001")) == 1
    api.chapters("B000000001")
    assert len(client.calls) == 1
    assert client.calls[0][1]["chapter_titles_type"] == "Flat"
    with pytest.raises(AudibleError, match="no chapters"):
        AudibleApi(FakeClient(metadata=_meta([])), decrypt_voucher=None).chapters("B000000002")


def test_license_decrypts_voucher_only_when_present():
    seen = []
    api = AudibleApi(FakeClient(license_response=_lr()), decrypt_voucher=lambda lr: seen.append(lr) or {"key": "k", "iv": "i"})
    assert api.license("B000000001").key == "k"
    assert len(seen) == 1
    api = AudibleApi(FakeClient(license_response=_lr(status="Denied")), decrypt_voucher=lambda lr: seen.append(lr))
    with pytest.raises(AudibleError):
        api.license("B000000001")
    assert len(seen) == 1


# --- ChapterCutter -----------------------------------------------------------

class Recorder:
    """Fake ffmpeg: writes the output file (last argument) and records the call."""

    def __init__(self, fail_on_decrypt=False):
        self.calls = []
        self.fail_on_decrypt = fail_on_decrypt

    def __call__(self, cmd):
        self.calls.append(cmd)
        if self.fail_on_decrypt and "-audible_key" in cmd:
            raise AudibleError("ffmpeg failed: bad key")
        with open(cmd[-1], "wb") as fh:
            fh.write(b"x")
        return "size=1KiB time=99:00:00.00 speed=1x"


def _fake_download(url, target):
    with open(target, "wb") as fh:
        fh.write(b"encrypted")


def test_cutter_decrypts_once_and_cleans_up_after_last_chapter(tmp_path):
    runner = Recorder()
    licenses = []
    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=runner, downloader=_fake_download)
    get_license = lambda: licenses.append(1) or License("u", "KEY", "IV")

    first = cutter.cut("B000000001", Chapter(0, "A", 0, 1500), 2, get_license)
    assert os.path.isfile(cutter.book_path("B000000001"))
    assert not os.path.exists(tmp_path / "B000000001.aaxc")
    second = cutter.cut("B000000001", Chapter(1, "B", 1500, 2500), 2, get_license)

    assert len(licenses) == 1
    decrypt, cut1, cut2 = runner.calls
    assert decrypt[decrypt.index("-audible_key") + 1] == "KEY"
    assert decrypt[decrypt.index("-audible_iv") + 1] == "IV"
    assert cut2[cut2.index("-ss") + 1] == "1.500" and cut2[cut2.index("-t") + 1] == "2.500"
    assert "libmp3lame" in cut1
    assert first.endswith(".mp3") and second.endswith(".mp3") and first != second
    assert not os.path.exists(cutter.book_path("B000000001"))


def test_cutter_without_key_skips_decrypt_arguments(tmp_path):
    runner = Recorder()
    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=runner, downloader=_fake_download)
    cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 1, lambda: License("u", None, None))
    assert "-audible_key" not in runner.calls[0]


def test_cutter_failed_decrypt_leaves_no_files(tmp_path):
    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=Recorder(fail_on_decrypt=True), downloader=_fake_download)
    with pytest.raises(AudibleError, match="bad key"):
        cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 1, lambda: License("u", "K", "I"))
    assert os.listdir(tmp_path) == []


def _authored(asin, title, *authors):
    return {"asin": asin, "title": title, "authors": [dict(a) for a in authors]}


def test_book_keeps_author_ids_and_pdf_flag():
    book = book_from_item({**_authored("B000000001", "X", {"name": "Tolkien", "asin": "B000AUTHOR"},
                                        {"name": "Ohne Seite"}), "pdf_url": "https://x/pdf"})
    assert book.author_ids == ["B000AUTHOR", "name:Ohne Seite"]
    assert book.has_pdf is True
    assert book_from_item({"asin": "B000000002"}).has_pdf is False


def test_authors_and_books_by_author():
    client = FakeClient(pages=[[
        _authored("B000000001", "Der Hobbit", {"name": "J. R. R. Tolkien", "asin": "B000AUTHOR"}),
        _authored("B000000002", "Silmarillion", {"name": "J. R. R. Tolkien", "asin": "B000AUTHOR"}),
        _authored("B000000003", "Momo", {"name": "Michael Ende"}),
    ]])
    api = AudibleApi(client, decrypt_voucher=None)
    assert api.authors("tolkien", 10) == [("B000AUTHOR", "J. R. R. Tolkien", 2)]
    assert [a[0] for a in api.authors("", 10)] == ["B000AUTHOR", "name:Michael Ende"]
    name, books = api.books_by_author("B000AUTHOR")
    assert name == "J. R. R. Tolkien" and [b.asin for b in books] == ["B000000001", "B000000002"]
    assert [b.asin for b in api.books_by_author("name:Michael Ende")[1]] == ["B000000003"]
    assert len(api.books_by_author("library")[1]) == 3
    with pytest.raises(AudibleError, match="No books by author"):
        api.books_by_author("B000NOBODY")


def test_pdf_link_follows_the_signed_redirect():
    import types

    class Session:
        def __init__(self, status, location=None):
            self.status, self.location, self.calls = status, location, []

        def get(self, url, follow_redirects):
            self.calls.append((url, follow_redirects))
            return types.SimpleNamespace(status_code=self.status, headers={"location": self.location} if self.location else {})

    client = FakeClient()
    client.auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="de"))
    client.session = Session(302, "https://cdn.example/x.pdf?sig=1")
    api = AudibleApi(client, decrypt_voucher=None)
    assert api.pdf_link("B000000001") == "https://cdn.example/x.pdf?sig=1"
    assert client.session.calls == [("https://www.audible.de/companion-file/B000000001", False)]
    client.session = Session(404)
    assert api.pdf_link("B000000001") is None


def test_pdf_link_ignores_a_redirect_to_the_sign_in_page():
    """Regression (review): a redirect to the Amazon sign-in would be saved as Booklet.pdf."""
    import types

    class Session:
        def __init__(self, location):
            self.location = location

        def get(self, url, follow_redirects):
            return types.SimpleNamespace(status_code=302, headers={"location": self.location})

    client = FakeClient()
    client.auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="de"))
    api = AudibleApi(client, decrypt_voucher=None)
    for location in ("https://www.amazon.de/ap/signin?openid.return_to=x", "/companion-file/B000000001",
                     "http://cdn.example/x.pdf", "https://www.audible.de/signin?x=1"):
        client.session = Session(location)
        assert api.pdf_link("B000000001") is None, location


def test_library_requests_genres():
    """Regression (review): category_ladders only comes back when its response group is asked for."""
    from audiblebooks.audible_api import LIBRARY_RESPONSE_GROUPS
    assert "category_ladders" in LIBRARY_RESPONSE_GROUPS.split(",")


def test_book_left_by_skipped_chapters_is_removed_on_a_later_cut(tmp_path):
    """Regression (review): the core skips existing chapters, so `done` never reaches `total`."""
    clock = [1_000_000.0]
    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=Recorder(), downloader=_fake_download, now=lambda: clock[0])
    cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 5, lambda: License("u", "K", "I"))
    old_book = cutter.book_path("B000000001")
    assert os.path.isfile(old_book)
    os.utime(old_book, (clock[0], clock[0]))

    clock[0] += CACHE_MAX_AGE_SECONDS + 1
    cutter.cut("B000000002", Chapter(0, "A", 0, 1000), 1, lambda: License("u", "K", "I"))
    assert not os.path.exists(old_book)


def test_book_in_use_is_kept_fresh(tmp_path):
    clock = [1_000_000.0]
    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=Recorder(), downloader=_fake_download, now=lambda: clock[0])
    cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 3, lambda: License("u", "K", "I"))
    clock[0] += CACHE_MAX_AGE_SECONDS - 10
    cutter.cut("B000000001", Chapter(1, "B", 1000, 1000), 3, lambda: License("u", "K", "I"))
    clock[0] += CACHE_MAX_AGE_SECONDS - 10
    cutter.cut("B000000001", Chapter(2, "C", 2000, 1000), 3,
               lambda: pytest.fail("book must still be cached, not fetched again"))


def test_failed_download_leaves_no_partial_file(tmp_path):
    def broken_download(url, target):
        with open(target + ".part", "wb") as fh:
            fh.write(b"half")
        raise OSError("connection reset")

    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=Recorder(), downloader=broken_download)
    with pytest.raises(OSError):
        cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 1, lambda: License("u", "K", "I"))
    assert os.listdir(tmp_path) == []


def test_failed_chapter_cut_leaves_no_temp_mp3(tmp_path):
    def runner(cmd):
        if "libmp3lame" in cmd:
            raise AudibleError("ffmpeg failed: disk full")
        return Recorder()(cmd)

    cutter = ChapterCutter(cache_dir=str(tmp_path), runner=runner, downloader=_fake_download)
    with pytest.raises(AudibleError, match="disk full"):
        cutter.cut("B000000001", Chapter(0, "A", 0, 1000), 2, lambda: License("u", "K", "I"))
    assert os.listdir(tmp_path) == []  # the book may be the cause: a retry downloads it again


def test_cutter_removes_stale_cache_files(tmp_path):
    old, fresh = tmp_path / "old.m4a", tmp_path / "fresh.m4a"
    old.write_bytes(b"x")
    fresh.write_bytes(b"x")
    now = os.path.getmtime(fresh)
    os.utime(old, (now - CACHE_MAX_AGE_SECONDS - 10, now - CACHE_MAX_AGE_SECONDS - 10))
    ChapterCutter(cache_dir=str(tmp_path), runner=Recorder(), downloader=_fake_download, now=lambda: now)
    assert sorted(os.listdir(tmp_path)) == ["fresh.m4a"]


# --- real ffmpeg -------------------------------------------------------------

def _ffprobe(path, entry):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", entry, "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.strip().splitlines()[0]


def test_real_ffmpeg_cuts_chapter_to_mp3(tmp_path):
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe must be on PATH"
    source = tmp_path / "source.m4a"
    run_ffmpeg(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-c:a", "aac", str(source)])

    def copy_download(url, target):
        shutil.copyfile(source, target)

    cutter = ChapterCutter(cache_dir=str(tmp_path / "cache"), downloader=copy_download)
    out = cutter.cut("B000000001", Chapter(1, "Mitte", 1000, 1000), 3, lambda: License("u", None, None))

    assert _ffprobe(out, "stream=codec_name") == "mp3"
    assert abs(float(_ffprobe(out, "format=duration")) - 1.0) < 0.1


def test_real_ffmpeg_pads_very_short_chapters_past_the_core_limit(tmp_path):
    """Regression (live test 2026-12-03): "Dedication" (a few seconds) was dropped as < 100 KB."""
    from audiblebooks.cutter import CORE_MIN_FILE_BYTES

    source = tmp_path / "source.m4a"
    run_ffmpeg(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                "-c:a", "aac", str(source)])
    cutter = ChapterCutter(cache_dir=str(tmp_path / "cache"), downloader=lambda url, t: shutil.copyfile(source, t))
    out = cutter.cut("B000000001", Chapter(0, "Dedication", 0, 2000), 2, lambda: License("u", None, None))
    assert os.path.getsize(out) >= CORE_MIN_FILE_BYTES
    assert _ffprobe(out, "stream=codec_name") == "mp3"
    assert abs(float(_ffprobe(out, "format=duration")) - 2.0) < 0.15


def test_real_ffmpeg_whole_book_keeps_audio_and_gets_chapter_marks(tmp_path):
    source = tmp_path / "source.m4a"
    run_ffmpeg(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                "-c:a", "aac", str(source)])
    cutter = ChapterCutter(cache_dir=str(tmp_path / "cache"), downloader=lambda url, t: shutil.copyfile(source, t))
    chapters = [Chapter(0, "Eins; mit = Zeichen", 0, 2000), Chapter(1, "Zwei", 2000, 4000)]
    out = cutter.whole_book("B000000001", "Der Hobbit", chapters, lambda: License("u", None, None))

    assert _ffprobe(out, "stream=codec_name") == "aac"
    assert abs(float(_ffprobe(out, "format=duration")) - 6.0) < 0.2
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", out],
                           capture_output=True, text=True, encoding="utf-8", check=True).stdout
    import json
    marks = json.loads(probe)["chapters"]
    assert [m["tags"]["title"] for m in marks] == ["Eins; mit = Zeichen", "Zwei"]
    assert [round(float(m["start_time"])) for m in marks] == [0, 2]
    assert sorted(os.listdir(tmp_path / "cache")) == [os.path.basename(out)]  # book and metadata file gone


def test_run_ffmpeg_reports_error_tail():
    with pytest.raises(AudibleError, match="ffmpeg failed"):
        run_ffmpeg(["ffmpeg", "-v", "error", "-i", "does-not-exist.m4a", "out.mp3"])
