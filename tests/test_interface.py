import json
import tempfile
import types

import audible
import pytest

from utils.models import CodecEnum, DownloadEnum, DownloadTypeEnum

from audiblebooks import interface
from audiblebooks.audible_api import AudibleError, Book, Chapter
from audiblebooks.interface import ModuleInterface, module_information, split_track_id, track_id_for


class ModuleError(Exception):
    pass


def _controller(tmp_path, settings=None, handlers=None):
    # Same layout as the core: data_folder = config/modules/<module>, settings in config/settings.json.
    data = tmp_path / "config" / "modules" / "audiblebooks"
    data.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(
        module_settings=settings or {"auth_file": str(tmp_path / "config" / "auth.json")},
        data_folder=str(data),
        module_error=ModuleError,
        get_gui_handler=lambda name: (handlers or {}).get(name),
    )


BOOK = Book(asin="B000000001", title="Der Hobbit", authors=["Tolkien"], narrators=["Heidenreich"],
            publisher="Hörverlag", release_date="2011-03-14", cover_url="c.jpg", runtime_seconds=600,
            description="Bilbo", genres=["Fantasy"], series="Mittelerde",
            author_ids=["B000AUTHOR"], has_pdf=True)
CHAPTERS = [Chapter(0, "Prolog", 0, 60_000), Chapter(1, "Kapitel 1", 60_000, 540_000)]


class FakeApi:
    def __init__(self, pdf="https://cdn.example/booklet.pdf"):
        self.licenses = 0
        self.pdf = pdf

    def search(self, query, limit):
        return [BOOK][:limit]

    def authors(self, query, limit):
        return [("B000AUTHOR", "Tolkien", 1), ("name:Unbekannt", "Unbekannt", 2)][:limit]

    def books_by_author(self, author):
        if author not in ("B000AUTHOR", "library"):
            raise AudibleError("no books")
        return ("Tolkien" if author != "library" else "Audible library"), [BOOK]

    def pdf_link(self, asin):
        if isinstance(self.pdf, Exception):
            raise self.pdf
        return self.pdf

    def book(self, asin):
        if asin != BOOK.asin:
            raise AudibleError("not in library")
        return BOOK

    def chapters(self, asin):
        self.book(asin)
        return CHAPTERS

    def license(self, asin):
        self.licenses += 1
        return "license"


class FakeCutter:
    def __init__(self):
        self.calls = []

    def cut(self, asin, chapter, total, get_license):
        self.calls.append((asin, chapter.index, total, get_license()))
        return f"/tmp/{asin}-{chapter.index}.mp3"

    def whole_book(self, asin, title, chapters, get_license):
        self.calls.append((asin, "book", title, len(chapters), get_license()))
        return f"/tmp/{asin}-book.m4a"


@pytest.fixture
def module(tmp_path):
    return ModuleInterface(_controller(tmp_path), api=FakeApi(), cutter=FakeCutter())


@pytest.fixture
def m4b_module(tmp_path):
    settings = {"auth_file": str(tmp_path / "config" / "auth.json"), "output_format": " M4B "}
    return ModuleInterface(_controller(tmp_path, settings=settings), api=FakeApi(), cutter=FakeCutter())


def test_module_information():
    assert module_information.service_name == "Audible"
    assert module_information.netlocation_constant == "audible"
    assert module_information.session_settings == {
        "locale": "de", "auth_file": "./config/audible-auth.json", "mp3_bitrate": "128k", "output_format": "mp3",
    }


# --- authors, library, PDF, M4B ------------------------------------------------

@pytest.mark.parametrize("link, artist_id", [
    ("https://www.audible.de/library/titles", "library"),
    ("https://www.audible.de/library/titles?ref=x", "library"),
    ("https://www.audible.de/library/titles?author=B000AUTHOR", "B000AUTHOR"),
    ("https://www.audible.de/library/titles?author=name%3AUnbekannt", "name:Unbekannt"),
    ("https://www.audible.de/author/J-R-R-Tolkien/b000apzoqa?ref=1", "B000APZOQA"),
])
def test_library_and_author_links_are_artists(module, link, artist_id):
    media = module.custom_url_parse(link)
    assert media.media_type is DownloadTypeEnum.artist and media.media_id == artist_id


def test_author_search(module):
    results = module.search(DownloadTypeEnum.artist, "tolk")
    assert [(r.result_id, r.name, r.additional) for r in results] == [
        ("B000AUTHOR", "Tolkien", ["1 book"]), ("name:Unbekannt", "Unbekannt", ["2 books"]),
    ]


def test_artist_info_lists_the_authors_books(module):
    info = module.get_artist_info("B000AUTHOR")
    assert (info.name, info.artist_id, info.albums) == ("Tolkien", "B000AUTHOR", ["B000000001@list"])
    assert module.get_artist_info("library").name == "Audible library"
    with pytest.raises(ModuleError, match="no books"):
        module.get_artist_info("B000NOBODY")


def test_album_carries_the_pdf_link(module):
    assert module.get_album_info("B000000001").booklet_url == "https://cdn.example/booklet.pdf"


def test_books_from_an_author_or_library_list_skip_the_pdf(module):
    """Regression (review): the core reads every listed book up front and keeps the AlbumInfo for hours;
    the signed PDF link expires meanwhile and an error page would be saved as Booklet.pdf."""
    album = module.get_album_info("B000000001@list")
    assert album.booklet_url is None
    assert (album.id, album.tracks[0]) == ("B000000001", "B000000001:0")


def test_m4b_mode_saves_no_booklet_or_description(m4b_module):
    """Regression (review): m4b books are singles in one shared folder; Booklet.pdf of the first book
    blocked the next one's and description.txt was overwritten by the last book."""
    album = m4b_module.get_album_info("B000000001")
    assert (album.booklet_url, album.description) == (None, None)


def test_pdf_failure_does_not_stop_the_book(tmp_path):
    module = ModuleInterface(_controller(tmp_path), api=FakeApi(pdf=RuntimeError("403")), cutter=FakeCutter())
    assert module.get_album_info("B000000001").booklet_url is None


def test_m4b_mode_makes_the_whole_book_one_track(m4b_module):
    album = m4b_module.get_album_info("B000000001")
    assert album.tracks == ["B000000001:book"]
    info = m4b_module.get_track_info("B000000001:book")
    assert (info.name, info.codec, info.duration) == ("Der Hobbit", CodecEnum.AAC, 600)
    assert (info.tags.track_number, info.tags.total_tracks) == (1, 1)
    download = m4b_module.get_track_download(**info.download_extra_kwargs)
    assert download.different_codec is CodecEnum.AAC
    assert download.temp_file_path.endswith("B000000001-book.m4a")
    assert m4b_module._cutter.calls == [("B000000001", "book", "Der Hobbit", 2, "license")]


def test_chapter_link_still_gives_one_chapter_in_m4b_mode(m4b_module):
    media = m4b_module.custom_url_parse("https://www.audible.de/pd/B000000001?chapter=0")
    assert m4b_module.get_track_info(media.media_id).codec is CodecEnum.MP3


def test_track_id_roundtrip_and_invalid():
    assert split_track_id(track_id_for("B000000001", 7)) == ("B000000001", 7)
    assert split_track_id(track_id_for("B000000001", "book")) == ("B000000001", None)
    with pytest.raises(AudibleError):
        split_track_id("B000000001")


def test_custom_url_parse(module):
    media = module.custom_url_parse("https://www.audible.de/pd/Der-Hobbit/B000000001?qid=1")
    assert media.media_type is DownloadTypeEnum.album and media.media_id == "B000000001"
    assert module.custom_url_parse("https://www.audible.de/search?keywords=x") is None


def test_chapter_link_downloads_only_that_chapter(module):
    """Regression (review): chapter rows of an expanded book could not be downloaded."""
    media = module.custom_url_parse("https://www.audible.de/pd/B000000001?chapter=1")
    assert media.media_type is DownloadTypeEnum.track and media.media_id == "B000000001:1"
    assert module.get_track_info(media.media_id).name == "Kapitel 1"


def test_search_returns_books_only_for_albums(module):
    # Hits are books (albums); a track or artist id would not resolve in the core (review).
    assert module.search(DownloadTypeEnum.track, "hobbit") == []
    assert module.search(DownloadTypeEnum.playlist, "hobbit") == []
    (result,) = module.search(DownloadTypeEnum.album, "hobbit", limit=5)
    assert (result.result_id, result.name, result.artists, result.year, result.duration) == (
        "B000000001", "Der Hobbit", ["Tolkien"], "2011", 600)
    assert result.additional == ["read by Heidenreich"]


def test_album_info_lists_chapters_as_tracks(module):
    album = module.get_album_info("B000000001")
    assert album.name == "Der Hobbit" and album.artist == "Tolkien"
    assert album.tracks == ["B000000001:0", "B000000001:1"]
    assert album.duration == 600 and album.label == "Hörverlag"


def test_album_info_unknown_book_raises_module_error(module):
    with pytest.raises(ModuleError, match="not in library"):
        module.get_album_info("B000000009")


def test_track_info_maps_chapter(module):
    info = module.get_track_info("B000000001:1")
    assert (info.name, info.album, info.album_id, info.artists) == ("Kapitel 1", "Der Hobbit", "B000000001", ["Tolkien"])
    assert info.codec is CodecEnum.MP3 and info.duration == 540
    assert (info.tags.track_number, info.tags.total_tracks) == (2, 2)
    assert info.tags.composer == "Heidenreich" and info.tags.comment == "Series: Mittelerde"
    assert info.download_extra_kwargs == {"track_id": "B000000001:1"}


@pytest.mark.parametrize("track_id", ["B000000001:5", "B000000001", "B000000009:0"])
def test_track_info_bad_ids_raise_module_error(module, track_id):
    with pytest.raises(ModuleError):
        module.get_track_info(track_id)


def test_track_download_returns_temp_mp3(module):
    info = module.get_track_download(**module.get_track_info("B000000001:0").download_extra_kwargs)
    assert info.download_type is DownloadEnum.TEMP_FILE_PATH
    assert info.different_codec is CodecEnum.MP3
    assert info.temp_file_path.endswith("B000000001-0.mp3")
    assert module._cutter.calls == [("B000000001", 0, 2, "license")]


# --- login -------------------------------------------------------------------

class FakeAuth:
    def __init__(self):
        self.saved = None

    def to_file(self, filename, encryption=None):
        self.saved = (filename, encryption)
        with open(filename, "w", encoding="utf-8") as fh:
            json.dump({"fake": True}, fh)


def test_login_uses_existing_auth_file(tmp_path, monkeypatch):
    auth_file = tmp_path / "config" / "auth.json"
    auth_file.parent.mkdir()
    auth_file.write_text("{}")
    loaded = []
    monkeypatch.setattr(audible.Authenticator, "from_file", classmethod(lambda cls, f: loaded.append(f) or "auth"))
    monkeypatch.setattr(audible.Authenticator, "from_login_external",
                        classmethod(lambda cls, **kw: pytest.fail("must not log in again")))
    module = ModuleInterface(_controller(tmp_path), cutter=FakeCutter())
    assert module._load_auth() == "auth"
    assert loaded == [str(auth_file)]


def test_first_login_goes_through_gui_dialog_and_saves_device(tmp_path, monkeypatch):
    dialog_calls = []
    handler = lambda url, name: dialog_calls.append((url, name)) or "https://www.amazon.de/ap/maplanding?code=x"
    created = FakeAuth()

    def fake_external(cls, locale, login_url_callback):
        assert locale == "uk"
        assert login_url_callback("https://login.example") == "https://www.amazon.de/ap/maplanding?code=x"
        return created

    monkeypatch.setattr(audible.Authenticator, "from_login_external", classmethod(fake_external))
    controller = _controller(tmp_path, settings={"locale": " uk ", "auth_file": str(tmp_path / "config" / "a.json")},
                             handlers={interface.GUI_LOGIN_HANDLER: handler})
    module = ModuleInterface(controller, cutter=FakeCutter())
    assert module._load_auth() is created
    assert dialog_calls == [("https://login.example", "Audible")]
    assert created.saved == (str(tmp_path / "config" / "a.json"), False)


def test_failed_login_becomes_module_error(tmp_path, monkeypatch):
    def boom(cls, **kw):
        raise RuntimeError("captcha")

    monkeypatch.setattr(audible.Authenticator, "from_login_external", classmethod(boom))
    module = ModuleInterface(_controller(tmp_path), cutter=FakeCutter())
    with pytest.raises(ModuleError, match="Audible login failed: captcha"):
        module.api()


def test_cancelled_login_dialog_gives_a_clear_error(tmp_path, monkeypatch):
    def fake_external(cls, locale, login_url_callback):
        login_url_callback("https://login.example")  # the lib would fail on the empty answer
        pytest.fail("must stop before the lib parses an empty URL")

    monkeypatch.setattr(audible.Authenticator, "from_login_external", classmethod(fake_external))
    controller = _controller(tmp_path, handlers={interface.GUI_LOGIN_HANDLER: lambda url, name: ""})
    module = ModuleInterface(controller, cutter=FakeCutter())
    with pytest.raises(ModuleError, match="Audible login cancelled"):
        module.api()


def test_broken_auth_file_names_the_file(tmp_path, monkeypatch):
    auth_file = tmp_path / "config" / "auth.json"
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    auth_file.write_text("not json")

    def boom(cls, f):
        raise ValueError("Expecting value")

    monkeypatch.setattr(audible.Authenticator, "from_file", classmethod(boom))
    module = ModuleInterface(_controller(tmp_path), cutter=FakeCutter())
    with pytest.raises(ModuleError, match=r"auth\.json .*delete the file to sign in again"):
        module.api()


def test_concurrent_first_use_logs_in_once(tmp_path, monkeypatch):
    import threading
    import time

    logins = []

    def slow_login(cls, locale, login_url_callback):
        logins.append(1)
        time.sleep(0.2)
        return FakeAuth()

    monkeypatch.setattr(audible.Authenticator, "from_login_external", classmethod(slow_login))
    monkeypatch.setattr(audible, "Client", lambda auth: object())
    module = ModuleInterface(_controller(tmp_path), cutter=FakeCutter())
    threads = [threading.Thread(target=module.api) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(logins) == 1


@pytest.mark.parametrize("call", [
    lambda m: m.get_album_info("B000000001"),
    lambda m: m.get_track_info("B000000001:0"),
    lambda m: m.get_track_download("B000000001:0"),
    lambda m: m.search(DownloadTypeEnum.album, "x"),
])
def test_unexpected_errors_become_module_errors(tmp_path, call):
    class BrokenApi(FakeApi):
        def search(self, query, limit):
            raise RuntimeError("HTTP 503")
        def book(self, asin):
            raise RuntimeError("HTTP 503")
        def chapters(self, asin):
            raise RuntimeError("HTTP 503")

    module = ModuleInterface(_controller(tmp_path), api=BrokenApi(), cutter=FakeCutter())
    with pytest.raises(ModuleError, match="HTTP 503"):
        call(module)


def test_relative_auth_file_resolves_against_config_folder(tmp_path):
    module = ModuleInterface(_controller(tmp_path, settings={"auth_file": "audible.json"}), cutter=FakeCutter())
    assert module.auth_file == str((tmp_path / "config" / "audible.json").resolve())


def test_ffmpeg_path_comes_from_orpheus_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # keep the real cutter's cache in tmp
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps({"global": {"advanced": {"ffmpeg_path": "C:/ff/ffmpeg.exe"}}}))
    module = ModuleInterface(_controller(tmp_path), api=FakeApi(), cutter=None)
    assert module._cutter.ffmpeg == "C:/ff/ffmpeg.exe"
