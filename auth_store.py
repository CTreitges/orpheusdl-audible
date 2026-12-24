"""Keeps the registered Audible device (the Amazon login) readable for the current user only.

Windows: the file is encrypted with DPAPI, so only the same Windows account can read it.
Other systems: the plain JSON of the `audible` package, readable for the owner only (mode 600).
A plain file from an older version is converted when it is loaded. It is replaced only after the
new file was read back and gave the same login; if anything fails it stays as it is and in use.
"""

import base64
import ctypes
import json
import os
import stat
import tempfile
import threading
import time
from typing import Callable, List, Optional, Tuple

from .audible_api import AudibleError

ENCRYPTED_FORMAT = 'orpheusdl-audible-dpapi'
OWNER_ONLY = 0o600
CRYPTPROTECT_UI_FORBIDDEN = 0x1
TEMP_PREFIX = '.audible-auth-'
TEMP_MAX_AGE_SECONDS = 60  # writing takes milliseconds; an older one is left from a killed program

# Two module instances of one app may load the same file together. Reentrant, because UserLogin (login_place.py)
# holds it around its own steps.
file_lock = threading.RLock()


class _DataBlob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]


class Dpapi:
    """Windows Data Protection API, bound to the current Windows account.

    https://learn.microsoft.com/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata
    """

    def protect(self, data: bytes) -> bytes:
        return self._call('CryptProtectData', data)

    def unprotect(self, data: bytes) -> bytes:
        return self._call('CryptUnprotectData', data)

    @staticmethod
    def _call(name: str, data: bytes) -> bytes:
        blob = ctypes.POINTER(_DataBlob)
        function = getattr(ctypes.WinDLL('crypt32', use_last_error=True), name)
        function.argtypes = [blob, ctypes.c_void_p, blob, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, blob]
        function.restype = ctypes.c_int
        local_free = ctypes.WinDLL('kernel32').LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p

        buffer = ctypes.create_string_buffer(data, len(data))
        source = _DataBlob(len(data), ctypes.addressof(buffer))
        result = _DataBlob()
        if not function(source, None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, result):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(result.data, result.size)
        finally:
            local_free(result.data)


def system_cipher() -> Optional[Dpapi]:
    return Dpapi() if os.name == 'nt' else None


class AuthStore:
    def __init__(self, path: str, warn: Callable[[str], None], cipher=None):
        self.path = path
        self._warn = warn
        self._cipher = cipher  # None: plain file, protected by its mode

    def exists(self) -> bool:
        return os.path.isfile(self.path)

    def load(self):
        """The stored login. A plain file is protected on the way."""
        with file_lock:
            remove_old_temp_files(os.path.dirname(os.path.realpath(self.path)))
            content, auth = self._read_login()
            if _encrypted_data(content) is not None:
                return auth
            try:
                if self._cipher:
                    self._write(auth, replaces=content)
                else:
                    self._restrict_mode()
            except Exception as e:
                if not self._is_encrypted():  # else another program was faster
                    self._warn(f'[Audible] Your login works, but {self.path} could not be protected ({e}). '
                               'It is still a plain file; the next start tries again.')
            return auth

    def read(self):
        """The stored login, the file stays as it is."""
        with file_lock:
            return self._read_login()[1]

    def save(self, auth) -> None:
        """Stores a new login. Never raises and never falls back to a plain file: the login works anyway."""
        with file_lock:
            try:
                self._write(auth)
            except Exception as e:
                self._warn(f'[Audible] You are signed in, but the login could not be saved to {self.path} ({e}). '
                           'You have to sign in again after a restart.')
                return
            try:
                if not self._cipher:
                    self._restrict_mode()
            except Exception as e:
                self._warn(f'[Audible] Other users of this computer may be able to read {self.path} ({e}).')

    def add(self, auth) -> None:
        """Stores a login where there is none yet. Raises, also if the file exists."""
        with file_lock:
            self._write(auth, new=True)

    def remove(self, login: dict) -> List[Tuple[str, Optional[Exception]]]:
        """Deletes the file if it holds this login (`Authenticator.to_dict()`).

        Returns what is still there: (path, error), the error is None if the file holds another login.
        """
        with file_lock:
            path = os.path.realpath(self.path)
            remove_old_temp_files(os.path.dirname(path))
            if not self.exists():
                return []
            try:
                if self.read().to_dict() != login:
                    return [(self.path, None)]
                os.remove(path)
                return []
            except Exception as e:
                return [(self.path, e)]

    def _read_login(self):
        """(content of the file, login)"""
        import audible

        content = read_file(self.path)
        if _encrypted_data(content) is None:
            try:
                return content, audible.Authenticator.from_file(self.path)
            except Exception:
                content = read_file(self.path)
                if _encrypted_data(content) is None:
                    raise
                # else another program converted it just now
        return content, audible.Authenticator.from_dict(json.loads(self._decrypt(_encrypted_data(content))))

    def _is_encrypted(self) -> bool:
        try:
            return _encrypted_data(read_file(self.path)) is not None
        except OSError:
            return False

    def _write(self, auth, replaces: Optional[bytes] = None, new: bool = False) -> None:
        import audible

        login = json.dumps(auth.to_dict(), indent=4).encode('utf-8')

        def check(written: bytes):
            if self._cipher:
                written = self._decrypt(_encrypted_data(written) or '')
            if written != login:
                raise AudibleError('the new file does not contain the same login')
            audible.Authenticator.from_dict(json.loads(written))

        # realpath: replace the file behind a link, not the link
        write_file(os.path.realpath(self.path), self._encrypt(login) if self._cipher else login,
                   check=check, replaces=replaces, new=new)

    def _restrict_mode(self) -> None:
        if stat.S_IMODE(os.stat(self.path).st_mode) & 0o077:
            os.chmod(self.path, OWNER_ONLY)
            # Some file systems (FAT, network shares) accept chmod without effect.
            if stat.S_IMODE(os.stat(self.path).st_mode) & 0o077:
                raise AudibleError('the file system keeps no access rights')

    def _encrypt(self, login: bytes) -> bytes:
        return json.dumps({
            'format': ENCRYPTED_FORMAT,
            'note': 'Audible login, readable only for the Windows account that created it.',
            'data': base64.b64encode(self._cipher.protect(login)).decode('ascii'),
        }, indent=4).encode('ascii')

    def _decrypt(self, encrypted: str) -> bytes:
        if not self._cipher:
            raise AudibleError('it was encrypted on Windows and can only be read there')
        try:
            data = base64.b64decode(encrypted, validate=True)
        except (TypeError, ValueError):
            raise AudibleError('the file is damaged')
        try:
            return self._cipher.unprotect(data)
        except OSError as e:
            raise AudibleError(f'it belongs to another Windows account or computer, or is damaged: {e}')


def write_file(path: str, content: bytes, check: Optional[Callable[[bytes], None]] = None,
               replaces: Optional[bytes] = None, new: bool = False, public: bool = False) -> None:
    """Writes a new file, reads it back and only then puts it in place of the old one.

    `check` gets what is on the disk and raises if that is not good. `replaces` is what the old file must
    still contain. With `new` an existing file is never replaced (FileExistsError). With `public` other
    accounts may read the file.
    """
    folder = os.path.dirname(path)
    # Windows: the profile is private anyway, and mode 700 would cut the inherited access rights (Python 3.13).
    # After one start as administrator the user could not open the folder any more.
    os.makedirs(folder, mode=0o777 if os.name == 'nt' else 0o700, exist_ok=True)
    remove_old_temp_files(folder)
    # mkstemp creates the file with mode 600
    handle, temp = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix='.tmp', dir=folder)
    try:
        with os.fdopen(handle, 'wb') as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if public:
            try:
                os.chmod(temp, 0o644)
            except OSError:
                pass  # a file system without access rights
        if check:
            check(read_file(temp))
        if replaces is not None and read_file(path) != replaces:
            raise AudibleError('the file was changed meanwhile')
        if new:
            _move_to_free_name(temp, path)
        else:
            os.replace(temp, path)
    finally:
        try:
            os.remove(temp)
        except OSError:
            pass  # it is in its place now


def _move_to_free_name(temp: str, path: str) -> None:
    if os.name == 'nt':
        os.rename(temp, path)  # refuses an existing file, elsewhere it would replace it
        return
    try:
        os.link(temp, path)
    except FileExistsError:
        raise
    except OSError:  # a file system without hard links
        if os.path.lexists(path):
            raise FileExistsError(f'{path} exists')
        os.replace(temp, path)


def remove_old_temp_files(folder: str) -> None:
    try:
        names = os.listdir(folder)
    except OSError:
        return  # no reason to stop: a folder may allow writing but not listing
    for name in names:
        path = os.path.join(folder, name)
        try:
            if (name.startswith(TEMP_PREFIX) and name.endswith('.tmp')
                    and time.time() - os.lstat(path).st_mtime > TEMP_MAX_AGE_SECONDS):
                os.remove(path)
        except OSError:
            pass


def read_file(path: str) -> bytes:
    with open(path, 'rb') as fh:
        return fh.read()


def _encrypted_data(content: bytes) -> Optional[str]:
    """The encrypted part of a file written by this module, None for any other file."""
    try:
        parsed = json.loads(content)
    except ValueError:
        return None
    if isinstance(parsed, dict) and parsed.get('format') == ENCRYPTED_FORMAT:
        return parsed.get('data') or ''
    return None
