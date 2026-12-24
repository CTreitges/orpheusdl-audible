"""The login file is protected: DPAPI on Windows, mode 600 elsewhere. Only made-up login data, only in tmp_path."""

import json
import os
import stat
import types

import audible
import pytest

from audiblebooks import auth_store
from audiblebooks.auth_store import ENCRYPTED_FORMAT, AuthStore
from audiblebooks.interface import ModuleInterface

windows_only = pytest.mark.skipif(os.name != "nt", reason="DPAPI exists only on Windows")
posix_only = pytest.mark.skipif(os.name == "nt", reason="file modes exist only outside Windows")

MARKER = "made-up-refresh-token"


class ModuleError(Exception):
    pass


class FakeCipher:
    """Reversible and unreadable, so that the file handling is tested on every system."""

    def protect(self, data):
        return b"sealed" + data[::-1]

    def unprotect(self, data):
        if not data.startswith(b"sealed"):
            raise OSError("bad data")
        return data[6:][::-1]


def login_data():
    dashes = "-" * 5
    return {
        "website_cookies": {"session-id": "1"},
        "adp_token": "{enc:a}{key:b}{iv:c}{name:d}{serial:Mg==}",
        "access_token": "Atna|made-up-access-token",
        "refresh_token": "Atnr|" + MARKER,
        "device_private_key": f"{dashes}BEGIN RSA PRIVATE KEY{dashes}\nbWFkZSB1cA==\n{dashes}END RSA PRIVATE KEY{dashes}\n",
        "store_authentication_cookie": {"cookie": "made-up"},
        "device_info": {"device_name": "Test"},
        "customer_info": {"name": "Jörg Müller"},
        "expires": 1.5,
        "locale_code": "de",
        "with_username": False,
        "activation_bytes": None,
    }


def new_login():
    return audible.Authenticator.from_dict(login_data())


@pytest.fixture
def auth_file(tmp_path):
    path = tmp_path / "config" / "auth.json"
    path.parent.mkdir()
    return path


@pytest.fixture
def plain_file(auth_file):
    new_login().to_file(auth_file, encryption=False)  # what the module wrote until now
    assert MARKER.encode() in auth_file.read_bytes()
    return auth_file


def make_module(auth_file, messages):
    """The module as the core creates it; `messages` collects what the user gets to see."""
    return ModuleInterface(types.SimpleNamespace(
        module_settings={"auth_file": str(auth_file)}, data_folder=str(auth_file.parent / "modules" / "audiblebooks"),
        module_error=ModuleError, get_gui_handler=lambda name: None,
        printer_controller=types.SimpleNamespace(oprint=messages.append),
    ), cutter=object())


def only_file(auth_file):
    return [p.name for p in auth_file.parent.iterdir()] == [auth_file.name]


# --- through the module, with what the system really offers -------------------------------------

def assert_protected(path):
    if os.name == "nt":
        content = path.read_bytes()
        assert MARKER.encode() not in content and b"made-up" not in content
        assert json.loads(content)["format"] == ENCRYPTED_FORMAT
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_plain_file_is_protected_on_first_load_and_still_works(plain_file):
    os.chmod(plain_file, 0o644)
    messages = []
    assert make_module(plain_file, messages)._load_auth().to_dict() == login_data()
    assert_protected(plain_file)
    assert make_module(plain_file, messages)._load_auth().to_dict() == login_data()
    assert messages == [] and only_file(plain_file)


def test_new_login_is_stored_protected(tmp_path, monkeypatch):
    path = tmp_path / "config" / "auth.json"  # the folder does not exist yet
    monkeypatch.setattr(audible.Authenticator, "from_login_external", classmethod(lambda cls, **kw: new_login()))
    messages = []
    make_module(path, messages)._load_auth()
    assert_protected(path)
    monkeypatch.setattr(audible.Authenticator, "from_login_external",
                        classmethod(lambda cls, **kw: pytest.fail("must not log in again")))
    assert make_module(path, messages)._load_auth().to_dict() == login_data()
    assert messages == [] and only_file(path)


@windows_only
def test_dpapi_round_trip_and_damaged_data():
    cipher = auth_store.system_cipher()
    sealed = cipher.protect(b"\x00secret\x00" * 500)
    assert b"secret" not in sealed
    assert cipher.unprotect(sealed) == b"\x00secret\x00" * 500
    with pytest.raises(OSError):
        cipher.unprotect(sealed[:-10])


@posix_only
def test_file_system_without_modes_is_reported(plain_file, monkeypatch):
    os.chmod(plain_file, 0o644)
    monkeypatch.setattr(auth_store.os, "chmod", lambda *a: None)
    messages = []
    assert make_module(plain_file, messages)._load_auth().to_dict() == login_data()
    assert len(messages) == 1 and "could not be protected" in messages[0]


# --- the conversion goes wrong: the old file stays, the login works, the user is told -----------

class RefusingCipher(FakeCipher):
    def protect(self, data):
        raise OSError("no key")


class ForgetfulCipher(FakeCipher):
    """Encrypts something that comes back different."""

    def unprotect(self, data):
        return super().unprotect(data).replace(b"Atnr|", b"Atnr|x")


class UnreadableCipher(FakeCipher):
    def unprotect(self, data):
        raise OSError("cannot decrypt")


def refuse(*args):
    raise PermissionError("in use")


@pytest.mark.parametrize("cipher, broken_call", [
    (RefusingCipher(), None), (ForgetfulCipher(), None), (UnreadableCipher(), None),
    (FakeCipher(), "replace"), (FakeCipher(), "fsync"),
])
def test_failed_conversion_keeps_the_plain_file_and_the_login(plain_file, monkeypatch, cipher, broken_call):
    before = plain_file.read_bytes()
    if broken_call:
        monkeypatch.setattr(auth_store.os, broken_call, refuse)
    messages = []
    auth = AuthStore(str(plain_file), messages.append, cipher).load()
    assert auth.to_dict() == login_data()
    assert plain_file.read_bytes() == before
    assert only_file(plain_file)
    assert len(messages) == 1 and str(plain_file) in messages[0] and "could not be protected" in messages[0]
    assert "made-up" not in messages[0]


def test_file_changed_during_the_conversion_is_not_overwritten(plain_file):
    newer = json.dumps({**login_data(), "refresh_token": "Atnr|newer"}).encode()

    class SlowCipher(FakeCipher):
        def protect(self, data):
            plain_file.write_bytes(newer)  # another program signs in meanwhile
            return super().protect(data)

    messages = []
    AuthStore(str(plain_file), messages.append, SlowCipher()).load()
    assert plain_file.read_bytes() == newer and only_file(plain_file)
    assert "changed meanwhile" in messages[0]


@pytest.mark.parametrize("cipher, broken_call", [(RefusingCipher(), None), (FakeCipher(), "replace")])
def test_unsaved_new_login_is_never_written_as_plain_text(auth_file, monkeypatch, cipher, broken_call):
    if broken_call:
        monkeypatch.setattr(auth_store.os, broken_call, refuse)
    messages = []
    AuthStore(str(auth_file), messages.append, cipher).save(new_login())
    assert list(auth_file.parent.iterdir()) == []
    assert len(messages) == 1 and "could not be saved" in messages[0] and "made-up" not in messages[0]


# --- files that cannot be read ------------------------------------------------------------------

@pytest.mark.parametrize("cipher, content, message", [
    (None, {"data": "c2VhbGVk"}, "encrypted on Windows"),
    (FakeCipher(), {"data": "Zm9yZWlnbg=="}, "another Windows account"),
    (FakeCipher(), {"data": "not base64!"}, "damaged"),
    (FakeCipher(), {"data": 5}, "damaged"),
    (FakeCipher(), {}, "damaged"),
])
def test_unreadable_encrypted_file_names_the_way_out_and_stays(auth_file, monkeypatch, cipher, content, message):
    auth_file.write_text(json.dumps({"format": ENCRYPTED_FORMAT, **content}))
    before = auth_file.read_bytes()
    monkeypatch.setattr("audiblebooks.interface.system_cipher", lambda: cipher)
    with pytest.raises(ModuleError, match=rf"auth\.json .*{message}.*delete the file to sign in again"):
        make_module(auth_file, []).api()
    assert auth_file.read_bytes() == before and only_file(auth_file)


def test_a_link_keeps_pointing_to_the_protected_file(plain_file, tmp_path):
    link = tmp_path / "link.json"
    try:
        link.symlink_to(plain_file)
    except OSError:
        pytest.skip("no right to create links")
    AuthStore(str(link), pytest.fail, FakeCipher()).load()
    assert link.is_symlink() and MARKER.encode() not in plain_file.read_bytes()
