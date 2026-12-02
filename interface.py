"""Audible module for OrpheusDL: downloads books from your own library as MP3 per chapter.

A book is an album, each chapter a track. The first use opens the Amazon login
in the browser (GUI dialog `audible_oauth_flow`, else a console prompt); the
registered device is stored in `auth_file` and reused from then on.
"""

import json
import os
import threading
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

from utils.models import (
    AlbumInfo, CodecEnum, CodecOptions, DownloadEnum, DownloadTypeEnum, ManualEnum,
    MediaIdentification, ModuleController, ModuleInformation, ModuleModes,
    QualityEnum, SearchResult, Tags, TrackDownloadInfo, TrackInfo,
)

from .audible_api import AudibleApi, AudibleError, Book, ChapterCutter, parse_asin

module_information = ModuleInformation(
    service_name='Audible',
    module_supported_modes=ModuleModes.download,
    session_settings={
        'locale': 'de',
        'auth_file': './config/audible-auth.json',
        'mp3_bitrate': '128k',
    },
    netlocation_constant='audible',
    test_url='https://www.audible.de/pd/B004V0JJZS',
    url_decoding=ManualEnum.manual,
    login_behaviour=ManualEnum.manual,
)

GUI_LOGIN_HANDLER = 'audible_oauth_flow'


def track_id_for(asin: str, index: int) -> str:
    return f'{asin}:{index}'


def split_track_id(track_id: str):
    asin, _, index = track_id.partition(':')
    if not index.isdigit():
        raise AudibleError(f'Not an Audible chapter id: {track_id}')
    return asin, int(index)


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


class ModuleInterface:
    def __init__(self, module_controller: ModuleController, api: Optional[AudibleApi] = None,
                 cutter: Optional[ChapterCutter] = None):
        self.module_controller = module_controller
        self.exception = module_controller.module_error
        settings = module_controller.module_settings
        self.locale = (settings.get('locale') or 'de').strip()
        self.auth_file = _resolve_path(settings.get('auth_file') or './config/audible-auth.json',
                                       module_controller.data_folder)
        self._api = api
        self._api_lock = threading.Lock()  # search and download may start the first login together
        self._cutter = cutter or ChapterCutter(
            ffmpeg=_ffmpeg_path(module_controller.data_folder),
            bitrate=settings.get('mp3_bitrate') or '128k',
        )

    # --- login -------------------------------------------------------------

    def _load_auth(self):
        import audible

        if os.path.isfile(self.auth_file):
            try:
                return audible.Authenticator.from_file(self.auth_file)
            except Exception as e:
                raise AudibleError(f'cannot read {self.auth_file} ({e}); delete the file to sign in again')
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
        os.makedirs(os.path.dirname(self.auth_file), exist_ok=True)
        auth.to_file(self.auth_file, encryption=False)
        return auth

    def api(self) -> AudibleApi:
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
            return self._api

    # --- lookup ------------------------------------------------------------

    def custom_url_parse(self, link: str) -> Optional[MediaIdentification]:
        asin = parse_asin(link)
        if not asin:
            return None
        # The GUI links a single chapter row as .../pd/<ASIN>?chapter=<index>.
        chapter = parse_qs(urlparse(link).query).get('chapter', [''])[0]
        if chapter.isdigit():
            return MediaIdentification(media_type=DownloadTypeEnum.track, media_id=track_id_for(asin, int(chapter)))
        return MediaIdentification(media_type=DownloadTypeEnum.album, media_id=asin)

    def _fail(self, what: str, error: Exception):
        """Every failure reaches the core as the module error, with a readable message."""
        if isinstance(error, self.exception):
            return error
        return self.exception(f'{what}: {error}')

    def search(self, query_type: DownloadTypeEnum, query: str, track_info: TrackInfo = None, limit: int = 10):
        # Hits are books (albums); chapters are the tracks inside a book.
        if query_type is not DownloadTypeEnum.album:
            return []
        try:
            books = self.api().search(query, limit)
        except Exception as e:
            raise self._fail('Audible search', e)
        return [
            SearchResult(
                result_id=book.asin,
                name=book.title,
                artists=book.authors,
                year=str(book.release_year) if book.release_year else None,
                duration=book.runtime_seconds,
                image_url=book.cover_url,
                additional=[f"read by {', '.join(book.narrators)}"] if book.narrators else None,
            )
            for book in books
        ]

    def get_album_info(self, album_id: str, data: Dict = None, **kwargs) -> AlbumInfo:
        try:
            api = self.api()
            book = api.book(album_id)
            chapters = api.chapters(album_id)
        except Exception as e:
            raise self._fail(f'Audible book {album_id}', e)
        return AlbumInfo(
            name=book.title,
            artist=', '.join(book.authors),
            artist_id=None,
            id=book.asin,
            tracks=[track_id_for(book.asin, c.index) for c in chapters],
            release_year=book.release_year,
            duration=sum(c.length_ms for c in chapters) // 1000,
            cover_url=book.cover_url,
            description=book.description,
            label=book.publisher,
        )

    def get_track_info(self, track_id: str, quality_tier: QualityEnum = None, codec_options: CodecOptions = None,
                       data: Dict = None, **kwargs) -> TrackInfo:
        try:
            api = self.api()
            asin, index = split_track_id(track_id)
            book: Book = api.book(asin)
            chapters = api.chapters(asin)
            chapter = chapters[index]
        except Exception as e:
            raise self._fail(f'Audible chapter {track_id}', e)
        return TrackInfo(
            name=chapter.title,
            album=book.title,
            album_id=asin,
            artists=book.authors,
            tags=Tags(
                album_artist=', '.join(book.authors),
                composer=', '.join(book.narrators) or None,
                track_number=index + 1,
                total_tracks=len(chapters),
                release_date=book.release_date,
                genres=book.genres,
                description=book.description,
                label=book.publisher,
                comment=f'Series: {book.series}' if book.series else None,
            ),
            codec=CodecEnum.MP3,
            cover_url=book.cover_url or '',
            release_year=book.release_year,
            duration=chapter.length_ms // 1000,
            id=track_id,
            sample_rate=44.1,
            download_extra_kwargs={'track_id': track_id},
        )

    # --- download ----------------------------------------------------------

    def get_track_download(self, track_id: str, quality_tier: QualityEnum = None, codec_options: CodecOptions = None,
                           **kwargs) -> TrackDownloadInfo:
        try:
            api = self.api()
            asin, index = split_track_id(track_id)
            chapters = api.chapters(asin)
            path = self._cutter.cut(asin, chapters[index], len(chapters), lambda: api.license(asin))
        except Exception as e:
            raise self._fail(f'Audible download {track_id}', e)
        return TrackDownloadInfo(
            download_type=DownloadEnum.TEMP_FILE_PATH,
            temp_file_path=path,
            different_codec=CodecEnum.MP3,
        )
