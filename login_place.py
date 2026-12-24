"""One fixed place per user for the Audible login, outside the program folder.

The program folder gets copied, passed on and thrown away; the login must not go with it. This applies to the
default setting only, a path the user chose stays as it is (AuthStore alone).

A login in the program folder moves on the first use: the new file is written, read back and loaded, and only then
the old one is replaced by a note without any login data. If anything fails, the old file stays in use.
The note is needed because OrpheusDL-GUI takes a file at the old place as the sign that Audible is signed in.
"""

import json
import os
import sys
from typing import Callable, List, Optional, Tuple

from .audible_api import AudibleError
from .auth_store import AuthStore, file_lock, read_file, remove_old_temp_files, write_file

FOLDER_NAME = 'orpheusdl-audible'
FILE_NAME = 'audible-auth.json'
NOTE_FORMAT = 'orpheusdl-audible-moved'
NOTE = json.dumps({
    'format': NOTE_FORMAT,
    'note': 'This file holds no login. The Audible login is stored in your user folder: '
            f'%LOCALAPPDATA%\\{FOLDER_NAME} (Windows), ~/Library/Application Support/{FOLDER_NAME} (macOS), '
            f'~/.config/{FOLDER_NAME} (Linux). Delete the file there to sign in again.',
}, indent=4).encode('ascii')


def user_folder() -> Optional[str]:
    """This module's folder in the user profile, None if the system names no profile."""
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or '~/AppData/Local'
    elif sys.platform == 'darwin':
        base = '~/Library/Application Support'
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or ''
        if not os.path.isabs(base):  # the XDG specification says to ignore relative paths
            base = '~/.config'
    base = os.path.expanduser(base)
    return os.path.normpath(os.path.join(base, FOLDER_NAME)) if os.path.isabs(base) else None


def _holds_login(path: str) -> bool:
    """True for every file but our note, also for a damaged one: what it was is for the user to decide."""
    if not os.path.isfile(path):
        return False
    try:
        parsed = json.loads(read_file(path))
    except (OSError, ValueError):
        return True
    return not (isinstance(parsed, dict) and parsed.get('format') == NOTE_FORMAT)


class UserLogin:
    """Used like AuthStore. `old_path` is the place in the program folder, `folder` the one in the user profile."""

    def __init__(self, old_path: str, folder: str, warn: Callable[[str], None], cipher=None):
        self._old = AuthStore(old_path, warn, cipher)
        self._fixed = AuthStore(os.path.join(folder, FILE_NAME), warn, cipher)
        self._warn = warn

    def _in_use(self) -> AuthStore:
        return self._old if _holds_login(self._old.path) else self._fixed

    @property
    def path(self) -> str:
        return self._in_use().path

    def exists(self) -> bool:
        with file_lock:
            if self._in_use().exists():
                return True
            self._remove_note()  # the login is gone, or the program folder came from another computer
            return False

    def read(self):
        return self._in_use().read()

    def _is_one_file(self) -> bool:
        """True if both paths lead to the same file, for example because `config` is a link to the profile."""
        try:
            return os.path.samefile(self._old.path, self._fixed.path)
        except OSError:
            return False

    def load(self):
        with file_lock:
            if not _holds_login(self._old.path):
                remove_old_temp_files(os.path.dirname(self._old.path))
                auth = self._fixed.load()
                self._leave_note()
                return auth
            if os.path.islink(self._old.path) or self._is_one_file():
                return self._old.load()  # the user keeps the login somewhere else on purpose
            auth = None
            try:
                before = read_file(self._old.path)
                auth = self._old.read()
                self._move(auth, before)
            except Exception as e:
                if auth and _holds_login(self._old.path):
                    copy = f' A second copy is in {self._fixed.path}.' if self._has_copy(auth) else ''
                    self._warn(f'[Audible] Your login works, but it could not be moved from {self._old.path} to '
                               f'{self._fixed.path} ({e}). It stays in the program folder.{copy}')
                try:
                    return self._old.load()
                except Exception:
                    if _holds_login(self._old.path):
                        raise
                    return self._fixed.load()  # another program moved it just now
            return auth

    def _has_copy(self, auth) -> bool:
        try:
            return self._fixed.read().to_dict() == auth.to_dict()
        except Exception:
            return False

    def _move(self, auth, before: bytes) -> None:
        try:
            self._fixed.add(auth)
        except FileExistsError:
            pass  # from an interrupted move, another program, or another copy of this program folder
        if self._fixed.load().to_dict() != auth.to_dict():
            raise AudibleError('there is already another login; delete the one you do not need')
        write_file(self._old.path, NOTE, replaces=before, public=True)

    def save(self, auth) -> None:
        with file_lock:
            self._fixed.save(auth)
            if self._fixed.exists():
                self._leave_note()

    def remove(self, login: dict) -> List[Tuple[str, Optional[Exception]]]:
        """Deletes this login, also a second copy that a failed move left behind. Returns the same as AuthStore."""
        with file_lock:
            remove_old_temp_files(os.path.dirname(self._old.path))
            left = self._old.remove(login) if _holds_login(self._old.path) else []
            left += self._fixed.remove(login)
            if not self._fixed.exists():
                self._remove_note()
            return left

    def _leave_note(self) -> None:
        try:
            if not os.path.isfile(self._old.path):
                dead_link = os.path.islink(self._old.path)  # to the GUI it looks like no login at all
                write_file(self._old.path, NOTE, new=not dead_link, public=True)
        except OSError:
            pass  # the login works; the GUI only leaves Audible out when it searches all services

    def _remove_note(self) -> None:
        try:
            if os.path.isfile(self._old.path) and not _holds_login(self._old.path):
                os.remove(self._old.path)
        except OSError:
            pass
