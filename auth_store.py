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
from typing import Callable, Optional

from .audible_api import AudibleError

ENCRYPTED_FORMAT = 'orpheusdl-audible-dpapi'
OWNER_ONLY = 0o600
CRYPTPROTECT_UI_FORBIDDEN = 0x1

_file_lock = threading.Lock()  # two module instances of one app may load the same file together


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
        import audible

        with _file_lock:
            content = _read(self.path)
            encrypted = _encrypted_data(content)
            if encrypted is not None:
                return audible.Authenticator.from_dict(json.loads(self._decrypt(encrypted)))
            auth = audible.Authenticator.from_file(self.path)
            try:
                if self._cipher:
                    self._write(auth, replaces=content)
                else:
                    self._restrict_mode()
            except Exception as e:
                self._warn(f'[Audible] Your login works, but {self.path} could not be protected ({e}). '
                           'It is still a plain file; the next start tries again.')
            return auth

    def save(self, auth) -> None:
        """Stores a new login. Never raises and never falls back to a plain file: the login works anyway."""
        with _file_lock:
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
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

    def _write(self, auth, replaces: Optional[bytes] = None) -> None:
        """Writes a new file, reads it back and only then puts it in place of the old one."""
        import audible

        login = json.dumps(auth.to_dict(), indent=4).encode('utf-8')
        target = os.path.realpath(self.path)  # replace the file behind a link, not the link
        # mkstemp creates the file with mode 600
        handle, temp = tempfile.mkstemp(prefix='.audible-auth-', suffix='.tmp', dir=os.path.dirname(target))
        try:
            with os.fdopen(handle, 'wb') as fh:
                fh.write(self._encrypt(login) if self._cipher else login)
                fh.flush()
                os.fsync(fh.fileno())
            written = _read(temp)
            if self._cipher:
                written = self._decrypt(_encrypted_data(written) or '')
            if written != login:
                raise AudibleError('the new file does not contain the same login')
            audible.Authenticator.from_dict(json.loads(written))
            if replaces is not None and _read(target) != replaces:
                raise AudibleError('the file was changed meanwhile')
            os.replace(temp, target)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise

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


def _read(path: str) -> bytes:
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
