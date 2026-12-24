"""Audible module for OrpheusDL: downloads books from your own library.

A book is an album; its tracks are the chapters as MP3 (default) or, with
output_format = m4b, the whole book as one file with chapter marks. An author
is an artist; the artist "library" is the whole library. The first use opens
the Amazon login in the browser (GUI dialog `audible_oauth_flow`, else a console
prompt); the registered device is stored protected (auth_store.py), by default in the
user's profile (login_place.py), and reused until `sign_out` is called.
"""

import json
import os
import threading
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

from utils.models import (
    AlbumInfo, ArtistInfo, CodecEnum, CodecOptions, DownloadEnum, DownloadTypeEnum, ManualEnum,
    MediaIdentification, ModuleController, ModuleInformation, ModuleModes,
    QualityEnum, SearchResult, Tags, TrackDownloadInfo, TrackInfo,
)

from .audible_api import AudibleApi, AudibleError, Book, parse_asin, parse_author_link
from .auth_store import AuthStore, system_cipher
from .cutter import ChapterCutter
from .login_place import UserLogin, user_folder

DEFAULT_AUTH_FILE = './config/audible-auth.json'  # stands for the fixed place in the user profile, see login_place.py

module_information = ModuleInformation(
    service_name='Audible',
    module_supported_modes=ModuleModes.download,
    session_settings={
        'locale': 'de',
        'auth_file': DEFAULT_AUTH_FILE,
        'mp3_bitrate': '128k',
        'output_format': 'mp3',  # mp3 = one MP3 per chapter, m4b = whole book with chapter marks
    },
    netlocation_constant='audible',
    test_url='https://www.audible.de/pd/B004V0JJZS',
    url_decoding=ManualEnum.manual,
    login_behaviour=ManualEnum.manual,
)

GUI_LOGIN_HANDLER = 'audible_oauth_flow'
WHOLE_BOOK = 'book'  # track id suffix for the whole book (m4b)
# Album id suffix for books from an author or library list. The core reads all of them up front and
# keeps the AlbumInfo for hours, longer than the signed PDF link lives, so these skip the PDF.
LISTED = '@list'


def track_id_for(asin: str, index) -> str:
    return f'{asin}:{index}'


def split_track_id(track_id: str):
    """(asin, chapter index) or (asin, None) for the whole book."""
    asin, _, part = track_id.partition(':')
    if part == WHOLE_BOOK:
        return asin, None
    if not part.isdigit():
        raise AudibleError(f'Not an Audible chapter id: {track_id}')
    return asin, int(part)


def _config_dir(data_folder: str) -> str:
    # The core passes data_folder = config/modules/<module>.
    return os.path.join(data_folder, '..', '..')


def _resolve_path(path: str, data_folder: str) -> str:
    if os.path.isabs(path):
        return path
    if path.startswith('./') or path.startswith('.\\'):
        return os.path.abspath(path)
    return os.path.abspath(os.path.join(_config_dir(data_folder), path))


def _ffmpeg_path(data_folder: str) -> str:
    """ffmpeg from OrpheusDL's global settings (config/settings.json)."""
    settings_path = os.path.join(_config_dir(data_folder), 'settings.json')
    try:
        with open(settings_path, 'r', encoding='utf-8') as fh:
            value = json.load(fh).get('global', {}).get('advanced', {}).get('ffmpeg_path')
    except (OSError, ValueError):
        value = None
    return value or 'ffmpeg'


def _amazon_error(answer) -> Optional[str]:
    """None if Amazon confirmed the sign-out, otherwise what is wrong with its answer.

    The library itself raises for every status but 200. Success has the same form as in the answer to a
    registration (`register` in the library), everything else does not count as a confirmation.
    """
    answer = answer if isinstance(answer, dict) else {}
    response = answer.get('response')
    response = response if isinstance(response, dict) else {}
    error = answer.get('error') or response.get('error')
    if isinstance(error, dict):
        error = error.get('message') or error.get('code') or error
    if error:
        return str(error)
    return None if isinstance(response.get('success'), dict) else 'unexpected answer'


class ModuleInterface:
    def __init__(self, module_controller: ModuleController, api: Optional[AudibleApi] = None,
                 cutter: Optional[ChapterCutter] = None):
        self.module_controller = module_controller
        self.exception = module_controller.module_error
        settings = module_controller.module_settings
        self.locale = (settings.get('locale') or 'de').strip()
        auth_file = str(settings.get('auth_file') or '').strip() or DEFAULT_AUTH_FILE
        self._default_place = auth_file.replace('\\', '/') == DEFAULT_AUTH_FILE
        self.auth_file = _resolve_path(auth_file, module_controller.data_folder)
        self.whole_books = str(settings.get('output_format') or 'mp3').strip().lower() == 'm4b'
        self._login_warnings = []
        self._api = api
        self._api_lock = threading.Lock()  # search and download may start the first login together
        self._cutter = cutter or ChapterCutter(
            ffmpeg=_ffmpeg_path(module_controller.data_folder),
            bitrate=settings.get('mp3_bitrate') or '128k',
        )

    # --- login -------------------------------------------------------------

    def _warn_login(self, message: str):
        self._login_warnings.append(message)
        self._print(message)

    def _repeat_login_warnings(self):
        """The GUI shows no module output during a search, where the login is usually loaded first.

        Messages from there come again with the next download, all others were visible the first time.
        """
        messages, self._login_warnings = self._login_warnings, []
        for message in messages:
            self._print(message)

    def _print(self, message: str):
        oprint = self.module_controller.printer_controller.oprint
        try:
            oprint(message)
        except UnicodeError:  # a console that cannot show every character of the path
            oprint(message.encode('ascii', 'replace').decode('ascii'))

    def _login_store(self):
        folder = user_folder() if self._default_place else None
        if folder:
            return UserLogin(self.auth_file, folder, self._warn_login, system_cipher())
        return AuthStore(self.auth_file, self._warn_login, system_cipher())

    def _load_auth(self):
        import audible

        store = self._login_store()
        if store.exists():
            path = store.path  # before loading: afterwards it may be the good file another program just wrote
            try:
                return store.load()
            except Exception as e:
                raise AudibleError(f'cannot read {path} ({e}); delete the file to sign in again')
        handler = self.module_controller.get_gui_handler(GUI_LOGIN_HANDLER)
        callback = None
        if handler:
            def callback(url):
                response = handler(url, 'Audible')
                if not response:
                    raise AudibleError('Audible login cancelled')
                return response
        try:
            auth = audible.Authenticator.from_login_external(locale=self.locale, login_url_callback=callback)
        except AudibleError:
            raise
        except Exception as e:
            raise AudibleError(f'Audible login failed: {e}')
        store.save(auth)
        return auth

    def api(self, in_search: bool = False) -> AudibleApi:
        with self._api_lock:
            if self._api is None:
                import audible
                from audible.aescipher import decrypt_voucher_from_licenserequest

                try:
                    auth = self._load_auth()
                except Exception as e:
                    raise self.exception(str(e))
                client = audible.Client(auth=auth)
                self._api = AudibleApi(client, lambda lr: decrypt_voucher_from_licenserequest(auth, lr))
                if not in_search:
                    self._login_warnings.clear()  # already seen, see _repeat_login_warnings
            return self._api

    def sign_out(self) -> bool:
        """Removes this device from the Amazon account, then deletes the stored login. False: nobody is signed in.

        Only for an explicit request of the user, nothing in this module calls it. As long as Amazon has not
        confirmed, the login stays: it is the only way to remove the device from here.
        """
        with self._api_lock:
            store = self._login_store()
            if not store.exists():
                self._print('[Audible] You are not signed in.')
                return False
            path = store.path
            try:
                auth = store.read()
                login = auth.to_dict()  # as stored; signing out may refresh the access token
            except Exception as e:
                raise self.exception(f'Audible sign-out failed: cannot read {path} ({e}). '
                                     'Remove the device in your Amazon account and delete the file.')
            try:
                answer = auth.deregister_device(deregister_all=False)  # never the user's other devices
                error = _amazon_error(answer)
                if error:
                    raise AudibleError(error)
            except Exception as e:
                raise self.exception(f'Audible sign-out failed: Amazon did not confirm it ({str(e) or type(e).__name__}). '
                                     f'The login stays in {path}. If the device is no longer listed in your '
                                     'Amazon account, delete the file.')
            self._api = None
            left = store.remove(login)
            stuck = ' and '.join(f'{path} ({error})' for path, error in left if error)
            others = ''.join(f' Another login is still stored in {path}; sign out again to remove that one, too.'
                             for path, error in left if not error)
            if stuck:
                raise self.exception(f'You are signed out of Audible, but the login could not be deleted: {stuck}. '
                                     f'Please delete it yourself.{others}')
            self._print(f'[Audible] You are signed out, this login was deleted.{others}')
            return True

    def _fail(self, what: str, error: Exception):
        """Every failure reaches the core as the module error, with a readable message."""
        if isinstance(error, self.exception):
            return error
        return self.exception(f'{what}: {error}')

    # --- lookup ------------------------------------------------------------

    def custom_url_parse(self, link: str) -> Optional[MediaIdentification]:
        author = parse_author_link(link)
        if author:
            return MediaIdentification(media_type=DownloadTypeEnum.artist, media_id=author)
        asin = parse_asin(link)
        if not asin:
            return None
        # The GUI links a single chapter row as .../pd/<ASIN>?chapter=<index>.
        chapter = parse_qs(urlparse(link).query).get('chapter', [''])[0]
        if chapter.isdigit():
            return MediaIdentification(media_type=DownloadTypeEnum.track, media_id=track_id_for(asin, int(chapter)))
        return MediaIdentification(media_type=DownloadTypeEnum.album, media_id=asin)

    def search(self, query_type: DownloadTypeEnum, query: str, track_info: TrackInfo = None, limit: int = 10):
        # Books are albums (chapters are the tracks inside), authors are artists.
        try:
            if query_type is DownloadTypeEnum.album:
                return [self._book_result(book) for book in self.api(in_search=True).search(query, limit)]
            if query_type is DownloadTypeEnum.artist:
                return [
                    SearchResult(result_id=aid, name=name, additional=[f'{count} book' + ('s' if count > 1 else '')])
                    for aid, name, count in self.api(in_search=True).authors(query, limit)
                ]
        except Exception as e:
            raise self._fail('Audible search', e)
        return []

    @staticmethod
    def _book_result(book: Book) -> SearchResult:
        return SearchResult(
            result_id=book.asin,
            name=book.title,
            artists=book.authors,
            year=str(book.release_year) if book.release_year else None,
            duration=book.runtime_seconds,
            image_url=book.cover_url,
            additional=[f"read by {', '.join(book.narrators)}"] if book.narrators else None,
        )

    def get_artist_info(self, artist_id: str, get_credited_albums: bool = True, data: Dict = None,
                        **kwargs) -> ArtistInfo:
        try:
            name, books = self.api().books_by_author(artist_id)
        except Exception as e:
            raise self._fail(f'Audible author {artist_id}', e)
        return ArtistInfo(name=name, artist_id=artist_id, albums=[b.asin + LISTED for b in books])

    def _booklet(self, api: AudibleApi, book: Book) -> Optional[str]:
        if not book.has_pdf:
            return None
        try:
            return api.pdf_link(book.asin)
        except Exception:
            return None  # the audio still downloads without the PDF

    def get_album_info(self, album_id: str, data: Dict = None, **kwargs) -> AlbumInfo:
        listed = album_id.endswith(LISTED)
        album_id = album_id.removesuffix(LISTED)
        try:
            api = self.api()
            book = api.book(album_id)
            chapters = api.chapters(album_id)
        except Exception as e:
            raise self._fail(f'Audible book {album_id}', e)
        if self.whole_books:
            tracks = [track_id_for(book.asin, WHOLE_BOOK)]
        else:
            tracks = [track_id_for(book.asin, c.index) for c in chapters]
        return AlbumInfo(
            name=book.title,
            artist=', '.join(book.authors),
            artist_id=book.author_ids[0] if book.author_ids else None,
            id=book.asin,
            tracks=tracks,
            release_year=book.release_year,
            duration=sum(c.length_ms for c in chapters) // 1000,
            cover_url=book.cover_url,
            # m4b books are singles sharing one folder: Booklet.pdf and description.txt would collide.
            booklet_url=None if listed or self.whole_books else self._booklet(api, book),
            description=None if self.whole_books else book.description,
            label=book.publisher,
        )

    def get_track_info(self, track_id: str, quality_tier: QualityEnum = None, codec_options: CodecOptions = None,
                       data: Dict = None, **kwargs) -> TrackInfo:
        try:
            api = self.api()
            asin, index = split_track_id(track_id)
            book: Book = api.book(asin)
            chapters = api.chapters(asin)
            chapter = chapters[index] if index is not None else None
        except Exception as e:
            raise self._fail(f'Audible chapter {track_id}', e)
        if chapter is None:  # whole book
            name, number, total = book.title, 1, 1
            duration_ms, codec = sum(c.length_ms for c in chapters), CodecEnum.AAC
        else:
            name, number, total = chapter.title, index + 1, len(chapters)
            duration_ms, codec = chapter.length_ms, CodecEnum.MP3
        return TrackInfo(
            name=name,
            album=book.title,
            album_id=asin,
            artists=book.authors,
            tags=Tags(
                album_artist=', '.join(book.authors),
                composer=', '.join(book.narrators) or None,
                track_number=number,
                total_tracks=total,
                release_date=book.release_date,
                genres=book.genres,
                description=book.description,
                label=book.publisher,
                comment=f'Series: {book.series}' if book.series else None,
            ),
            codec=codec,
            cover_url=book.cover_url or '',
            release_year=book.release_year,
            duration=duration_ms // 1000,
            id=track_id,
            sample_rate=44.1,
            download_extra_kwargs={'track_id': track_id},
        )

    # --- download ----------------------------------------------------------

    def get_track_download(self, track_id: str, quality_tier: QualityEnum = None, codec_options: CodecOptions = None,
                           **kwargs) -> TrackDownloadInfo:
        try:
            api = self.api()
            self._repeat_login_warnings()
            asin, index = split_track_id(track_id)
            chapters = api.chapters(asin)
            get_license = lambda: api.license(asin)  # noqa: E731
            if index is None:
                path = self._cutter.whole_book(asin, api.book(asin).title, chapters, get_license)
                codec = CodecEnum.AAC
            else:
                path = self._cutter.cut(asin, chapters[index], len(chapters), get_license)
                codec = CodecEnum.MP3
        except Exception as e:
            raise self._fail(f'Audible download {track_id}', e)
        return TrackDownloadInfo(download_type=DownloadEnum.TEMP_FILE_PATH, temp_file_path=path, different_codec=codec)
