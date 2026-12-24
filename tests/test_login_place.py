"""The login lives outside the program folder, and `sign_out` ends it. Only made-up login data, only in tmp_path."""

import base64
import json
import os
import stat
import subprocess
import types
from pathlib import Path

import audible
import pytest

from audiblebooks import auth_store, login_place
from audiblebooks.interface import DEFAULT_AUTH_FILE, ModuleInterface
from audiblebooks.login_place import FILE_NAME, NOTE, user_folder
from test_auth_store import (
    MARKER, FakeCipher, ModuleError, RefusingCipher, assert_protected, login_data, new_login, posix_only, refuse,
    windows_only,
)


@pytest.fixture
def program(tmp_path, monkeypatch):
    """The program folder; the core and the GUI make it the current folder."""
    folder = tmp_path / "program"
    (folder / "config").mkdir(parents=True)
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def old_file(program):
    return program / "config" / "audible-auth.json"


@pytest.fixture
def fixed_file(user_profile):
    path = Path(user_folder()) / FILE_NAME
    assert user_profile in path.parents
    return path


def make_module(messages, auth_file=DEFAULT_AUTH_FILE):
    return ModuleInterface(types.SimpleNamespace(
        module_settings={"auth_file": auth_file}, data_folder=os.path.join("config", "modules", "audiblebooks"),
        module_error=ModuleError, get_gui_handler=lambda name: None,
        printer_controller=types.SimpleNamespace(oprint=messages.append),
    ), cutter=object())


def write_plain(path, **changes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**login_data(), **changes}), encoding="utf-8")
    return path.read_bytes()


def load(messages, **kwargs):
    return make_module(messages, **kwargs)._load_auth().to_dict()


def allow_login(monkeypatch, login=new_login):
    calls = []
    monkeypatch.setattr(audible.Authenticator, "from_login_external",
                        classmethod(lambda cls, **kwargs: calls.append(1) or login()))
    return calls


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def test_no_test_reaches_amazon_by_accident():
    """Not by a call: without the replacement in conftest.py it would open the real login."""
    for name in ("from_login_external", "deregister_device"):
        assert getattr(audible.Authenticator, name).__module__ == "conftest"


# --- where the login is stored -------------------------------------------------------------------

@pytest.mark.parametrize("system, platform, env, expected", [
    ("nt", "win32", {"LOCALAPPDATA": "{home}/Local"}, "{home}/Local/orpheusdl-audible"),
    ("nt", "win32", {}, "{home}/AppData/Local/orpheusdl-audible"),
    ("posix", "darwin", {"XDG_CONFIG_HOME": "{home}/xdg"}, "{home}/Library/Application Support/orpheusdl-audible"),
    ("posix", "linux", {"XDG_CONFIG_HOME": "{home}/xdg"}, "{home}/xdg/orpheusdl-audible"),
    ("posix", "linux", {"XDG_CONFIG_HOME": "relative"}, "{home}/.config/orpheusdl-audible"),
    ("posix", "linux", {}, "{home}/.config/orpheusdl-audible"),
])
def test_folder_in_the_user_profile(tmp_path, monkeypatch, system, platform, env, expected):
    home = str(tmp_path)
    for name in ("LOCALAPPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**env, "HOME": home, "USERPROFILE": home}.items():
        monkeypatch.setenv(name, value.format(home=home))
    monkeypatch.setattr(login_place, "os", types.SimpleNamespace(name=system, environ=os.environ, path=os.path))
    monkeypatch.setattr(login_place.sys, "platform", platform)
    assert user_folder() == os.path.normpath(expected.format(home=home))


def test_without_a_user_profile_the_login_stays_in_the_program_folder(old_file, monkeypatch):
    write_plain(old_file)
    monkeypatch.setattr("audiblebooks.interface.user_folder", lambda: None)
    assert load([]) == login_data()
    assert_protected(old_file)


@pytest.mark.parametrize("setting", [None, "", " ./config/audible-auth.json ", ".\\config\\audible-auth.json"])
def test_new_login_is_stored_in_the_user_profile(program, old_file, fixed_file, monkeypatch, setting):
    if setting and "\\" in setting and os.name != "nt":
        old_file = program / ".\\config\\audible-auth.json"
    calls, messages = allow_login(monkeypatch), []
    assert load(messages, auth_file=setting) == login_data()
    assert_protected(fixed_file)
    assert old_file.read_bytes() == NOTE and names(fixed_file.parent) == [FILE_NAME]
    assert load(messages, auth_file=setting) == login_data()
    assert calls == [1] and messages == []


def test_login_that_could_not_be_saved_leaves_no_note(program, fixed_file, monkeypatch):
    allow_login(monkeypatch)
    fixed_file.parent.write_text("a file where the folder should be")
    messages = []
    assert load(messages) == login_data()
    assert not gui_says_signed_in(program)
    assert len(messages) == 1 and "could not be saved" in messages[0]


# --- an existing login moves ---------------------------------------------------------------------

def gui_says_signed_in(program):
    """`_audible_has_auth_file` in OrpheusDL-GUI (gui.py) with the default setting."""
    return os.path.isfile(os.path.join(str(program), "config/audible-auth.json"))


@pytest.mark.parametrize("protected", [False, True])
def test_login_moves_out_of_the_program_folder(program, old_file, fixed_file, protected):
    write_plain(old_file)
    if protected:  # what the version before this one left
        make_module([], auth_file=str(old_file))._load_auth()
        assert_protected(old_file)
    messages = []
    assert load(messages) == login_data()
    assert_protected(fixed_file)
    assert old_file.read_bytes() == NOTE and MARKER.encode() not in NOTE
    assert names(old_file.parent) == names(fixed_file.parent) == [FILE_NAME]
    assert gui_says_signed_in(program)
    assert load(messages) == login_data()
    assert messages == []


@pytest.mark.parametrize("setting", ["{folder}/config/audible-auth.json", "audible-auth.json", "./config/mine.json"])
def test_a_path_the_user_chose_stays(program, old_file, fixed_file, setting):
    path = program / "config" / ("mine.json" if "mine" in setting else "audible-auth.json")
    write_plain(path)
    assert load([], auth_file=setting.format(folder=program)) == login_data()
    assert_protected(path)
    assert not fixed_file.parent.exists() and names(path.parent) == [path.name]


def test_a_link_in_the_program_folder_stays(old_file, fixed_file, tmp_path):
    target = tmp_path / "elsewhere.json"
    write_plain(target)
    try:
        old_file.symlink_to(target)
    except OSError:
        pytest.skip("no right to create links")
    assert load([]) == login_data()
    assert old_file.is_symlink() and not fixed_file.exists()
    assert_protected(target)


def link_folder(link, target):
    if os.name == "nt":  # a junction needs no special right
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("protected", [False, True])
def test_config_folder_that_leads_to_the_profile_keeps_its_login(program, old_file, fixed_file, protected):
    """Regression (review): both paths are the same file, the note replaced the only login."""
    write_plain(fixed_file)
    if protected:
        make_module([], auth_file=str(fixed_file))._load_auth()
    old_file.parent.rmdir()
    link_folder(old_file.parent, fixed_file.parent)
    messages = []
    assert load(messages) == login_data()
    assert load(messages) == login_data()
    assert_protected(fixed_file)
    assert messages == [] and names(fixed_file.parent) == [FILE_NAME]


def test_note_replaces_a_link_without_a_target(program, old_file, tmp_path, monkeypatch):
    """Regression (review): the GUI took the new login for "not signed in" from then on."""
    target = tmp_path / "elsewhere.json"
    try:
        old_file.symlink_to(target)
    except OSError:
        pytest.skip("no right to create links")
    allow_login(monkeypatch)
    messages = []
    assert load(messages) == login_data()
    assert gui_says_signed_in(program) and not old_file.is_symlink() and not target.exists()
    assert old_file.read_bytes() == NOTE and messages == []


@posix_only
@pytest.mark.parametrize("umask", [0o000, 0o077])
def test_note_is_readable_for_other_accounts_and_the_login_is_not(old_file, fixed_file, umask):
    """A shared program folder: a note that cannot be read would count as a login there."""
    write_plain(old_file)
    before = os.umask(umask)
    try:
        load([])
    finally:
        os.umask(before)
    assert old_file.read_bytes() == NOTE and stat.S_IMODE(old_file.stat().st_mode) == 0o644
    assert stat.S_IMODE(fixed_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(fixed_file.parent.stat().st_mode) == 0o700


@windows_only
def test_folder_in_the_profile_inherits_its_access_rights(old_file, fixed_file):
    """Mode 700 cuts the inheritance (Python 3.13): after one start as administrator the user would be locked out."""
    def icacls(*args):
        return subprocess.run(["icacls", *args], cwd=home, capture_output=True, check=True).stdout.split()[1:]

    home = fixed_file.parents[1]
    icacls(".", "/grant", "*S-1-5-32-545:(OI)(CI)(RX)")  # the group Users: a right that only an heir gets
    (home / "ordinary").mkdir()
    write_plain(old_file)
    load([])
    assert icacls(fixed_file.parent.name) == icacls("ordinary")


def test_another_copy_of_the_program_folder_uses_the_login_in_the_profile(program, old_file, fixed_file):
    write_plain(fixed_file)
    messages = []
    assert not gui_says_signed_in(program)
    assert load(messages) == login_data()
    assert gui_says_signed_in(program) and messages == []


def test_copy_with_the_same_login_is_given_up(old_file, fixed_file):
    """Also the state after a program was killed between the two steps."""
    write_plain(old_file)
    write_plain(fixed_file)
    messages = []
    assert load(messages) == login_data()
    assert old_file.read_bytes() == NOTE and messages == []
    assert_protected(fixed_file)


def test_note_without_a_login_is_not_taken_for_one(program, old_file, fixed_file, monkeypatch):
    """The program folder came from another computer, or the login in the profile was deleted."""
    old_file.write_bytes(NOTE)

    def cancelled():
        assert not gui_says_signed_in(program)
        raise RuntimeError("cancelled")

    calls = allow_login(monkeypatch, cancelled)
    with pytest.raises(ModuleError, match="Audible login failed"):
        make_module([]).api()
    assert calls == [1] and not old_file.exists() and not fixed_file.exists()


def test_plain_leftover_in_the_program_folder_is_removed(old_file, fixed_file):
    write_plain(fixed_file)
    old_file.write_bytes(NOTE)
    leftover = old_file.parent / ".audible-auth-a.tmp"
    leftover.write_text(MARKER)
    os.utime(leftover, (1, 1))
    load([])
    assert names(old_file.parent) == [FILE_NAME]


# --- the move goes wrong: the old file stays in use ----------------------------------------------

def test_another_login_in_the_profile_is_never_replaced(old_file, fixed_file):
    write_plain(fixed_file, refresh_token="Atnr|other")
    write_plain(old_file)
    messages = []
    assert load(messages) == login_data()
    assert_protected(old_file)
    assert load(messages) == login_data()
    assert make_module([], auth_file=str(fixed_file))._load_auth().refresh_token == "Atnr|other"
    assert len(messages) == 2 and str(old_file) in messages[0] and str(fixed_file) in messages[0]
    assert "another login" in messages[0] and "made-up" not in messages[0] and "second copy" not in messages[0]


def test_profile_that_cannot_be_written_keeps_the_old_file(old_file, fixed_file):
    write_plain(old_file)
    fixed_file.parent.write_text("a file where the folder should be")
    messages = []
    assert load(messages) == login_data()
    assert_protected(old_file)
    assert len(messages) == 1 and "could not be moved" in messages[0] and "second copy" not in messages[0]


def with_another_token(content):
    sealed = FakeCipher().protect(json.dumps({**login_data(), "refresh_token": "Atnr|x"}).encode())
    return json.dumps({**json.loads(content), "data": base64.b64encode(sealed).decode()}).encode()


@pytest.mark.parametrize("damage", [lambda content: content[:40], with_another_token], ids=["cut off", "changed"])
def test_new_file_that_reads_back_wrong_is_not_used(old_file, fixed_file, monkeypatch, damage):
    before = write_plain(old_file)
    monkeypatch.setattr("audiblebooks.interface.system_cipher", FakeCipher)
    real, temp_files = auth_store.read_file, []

    def bad_disk(path):
        content = real(path)
        if auth_store.TEMP_PREFIX not in str(path):
            return content
        temp_files.append(path)
        return damage(content)

    monkeypatch.setattr(auth_store, "read_file", bad_disk)
    messages = []
    assert load(messages) == login_data()
    assert temp_files and not fixed_file.exists() and old_file.read_bytes() == before
    assert "could not be moved" in messages[0]


def test_old_file_that_cannot_be_replaced_stays_in_use_and_is_moved_later(old_file, fixed_file, monkeypatch):
    before = write_plain(old_file)
    messages = []
    with monkeypatch.context() as patch:
        real = os.replace
        patch.setattr(os, "replace", lambda a, b: refuse() if str(b) == str(old_file) else real(a, b))
        assert load(messages) == login_data()
    assert old_file.read_bytes() == before
    assert "could not be moved" in messages[0] and f"second copy is in {fixed_file}" in messages[0]
    messages.clear()
    assert load(messages) == login_data()
    assert old_file.read_bytes() == NOTE and messages == []


def test_old_file_changed_during_the_move_is_not_lost(old_file, monkeypatch):
    write_plain(old_file)
    real = auth_store.AuthStore.add

    def slow(self, auth):
        real(self, auth)
        write_plain(old_file, refresh_token="Atnr|newer")  # an older version signs in meanwhile

    monkeypatch.setattr(auth_store.AuthStore, "add", slow)
    messages = []
    assert load(messages)["refresh_token"] == "Atnr|newer"
    assert old_file.read_bytes() != NOTE and "changed meanwhile" in messages[0]


def test_another_program_finishes_the_move_after_ours_failed(old_file, fixed_file, monkeypatch):
    """Regression (review): on Windows the old file cannot be replaced while another program reads it."""
    write_plain(old_file)
    real_replace, real_load = os.replace, auth_store.AuthStore.load

    def load_after_the_other_program(self):
        if self.path == str(old_file):
            old_file.write_bytes(NOTE)
        return real_load(self)

    monkeypatch.setattr(os, "replace", lambda a, b: refuse() if str(b) == str(old_file) else real_replace(a, b))
    monkeypatch.setattr(auth_store.AuthStore, "load", load_after_the_other_program)
    assert load([]) == login_data()
    assert old_file.read_bytes() == NOTE and fixed_file.is_file()


def test_failed_load_never_names_a_file_it_did_not_read(old_file, fixed_file, monkeypatch):
    """Regression (review): the message told the user to delete the good file in the profile."""
    old_file.write_text("damaged")

    def load_fails(self):
        write_plain(fixed_file)
        old_file.write_bytes(NOTE)
        raise RuntimeError("damaged")

    monkeypatch.setattr(login_place.UserLogin, "load", load_fails)
    with pytest.raises(ModuleError) as error:
        make_module([]).api()
    assert str(old_file) in str(error.value) and str(fixed_file) not in str(error.value)


@pytest.mark.parametrize("moment", ["before the read", "after the read"])
def test_another_program_moves_the_login_at_the_same_time(old_file, fixed_file, monkeypatch, moment):
    write_plain(old_file)
    real = auth_store.AuthStore.read

    def raced(self):
        if self.path != str(old_file):
            return real(self)
        auth = real(self) if moment == "after the read" else None
        write_plain(fixed_file)
        old_file.write_bytes(NOTE)
        return auth or real(self)

    monkeypatch.setattr(auth_store.AuthStore, "read", raced)
    messages = []
    assert load(messages) == login_data()
    assert old_file.read_bytes() == NOTE and messages == []


def test_unreadable_old_file_is_named_and_stays(old_file, fixed_file):
    old_file.write_text("damaged")
    messages = []
    with pytest.raises(ModuleError, match=r"cannot read .*program.*audible-auth\.json .*delete the file"):
        make_module(messages).api()
    assert messages == []  # above all not "Your login works, but ..."
    assert old_file.read_text() == "damaged" and not fixed_file.exists()


def test_unreadable_file_in_the_profile_is_named(old_file, fixed_file):
    old_file.write_bytes(NOTE)
    fixed_file.parent.mkdir()
    fixed_file.write_text("damaged")
    with pytest.raises(ModuleError, match=r"cannot read .*orpheusdl-audible.*audible-auth\.json .*delete the file"):
        make_module([]).api()
    assert fixed_file.read_text() == "damaged"


def test_note_that_cannot_be_written_does_not_stop_the_login(old_file, fixed_file, monkeypatch):
    write_plain(fixed_file)
    load([])
    old_file.unlink()
    monkeypatch.setattr(login_place, "write_file", lambda *args, **kwargs: refuse())
    messages = []
    assert load(messages) == login_data() and messages == []


@posix_only
@pytest.mark.parametrize("exists", [False, True])
def test_file_system_without_hard_links(old_file, fixed_file, monkeypatch, exists):
    write_plain(old_file)
    if exists:
        write_plain(fixed_file, refresh_token="Atnr|other")
    monkeypatch.setattr(os, "link", refuse)
    messages = []
    assert load(messages) == login_data()
    assert (old_file.read_bytes() == NOTE) is not exists
    assert make_module([], auth_file=str(fixed_file))._load_auth().refresh_token == (
        "Atnr|other" if exists else login_data()["refresh_token"])


# --- sign out ------------------------------------------------------------------------------------

@pytest.fixture
def amazon(monkeypatch):
    """Stands for Amazon: collects the calls, `answer` is returned or raised."""
    state = types.SimpleNamespace(calls=[], answer={"response": {"success": {}}, "request_id": "1"})

    def deregister(self, deregister_all=False):
        state.calls.append((self.refresh_token, deregister_all))
        self.access_token = "Atna|refreshed"  # what the library does with an expired token
        if isinstance(state.answer, Exception):
            raise state.answer
        return state.answer

    monkeypatch.setattr(audible.Authenticator, "deregister_device", deregister)
    return state


def test_sign_out_removes_only_this_device_and_the_login(program, old_file, fixed_file, amazon, monkeypatch):
    write_plain(old_file)
    messages = []
    module = make_module(messages)
    module._load_auth()
    module._api = object()
    assert module.sign_out() is True
    assert amazon.calls == [(login_data()["refresh_token"], False)]
    assert not fixed_file.exists() and not old_file.exists() and not gui_says_signed_in(program)
    assert module._api is None and len(messages) == 1 and "signed out" in messages[0]
    calls = allow_login(monkeypatch)
    module._load_auth()
    assert calls == [1]  # the next use asks for a new login


@pytest.mark.parametrize("answer, reason", [
    (RuntimeError("HTTP 503"), "HTTP 503"),
    (TimeoutError(), "TimeoutError"),
    ({"response": {"error": {"code": "InvalidToken", "message": "The token is invalid"}}}, "The token is invalid"),
    ({"error": "invalid_request"}, "invalid_request"),
    ({"response": {"success": {}, "error": {"code": "ServerError"}}}, "ServerError"),
    *[(answer, "unexpected answer") for answer in (
        None, {}, [], "success", {"response": {}}, {"response": "success"}, {"response": {"error": {}}},
        {"success": {}}, {"message": "Forbidden"}, {"response": {"challenge": {}}}, {"response": {"success": None}},
        {"response": {"success": False}})],
])
def test_login_stays_if_amazon_does_not_confirm(old_file, fixed_file, amazon, answer, reason):
    write_plain(old_file)
    module = make_module([])
    module._load_auth()
    module._api = api = object()
    before = fixed_file.read_bytes()
    amazon.answer = answer
    with pytest.raises(ModuleError, match="did not confirm") as error:
        module.sign_out()
    assert reason in str(error.value) and str(fixed_file) in str(error.value) and "made-up" not in str(error.value)
    assert fixed_file.read_bytes() == before and old_file.read_bytes() == NOTE and module._api is api


def test_sign_out_without_a_login_asks_nobody(old_file, amazon, monkeypatch):
    calls, messages = allow_login(monkeypatch), []
    assert make_module(messages).sign_out() is False
    assert amazon.calls == [] and calls == [] and "not signed in" in messages[0]


def test_sign_out_with_a_path_the_user_chose(program, fixed_file, amazon):
    write_plain(fixed_file, refresh_token="Atnr|other")
    path = program / "config" / "mine.json"
    write_plain(path)
    assert make_module([], auth_file="./config/mine.json").sign_out() is True
    assert not path.exists() and fixed_file.is_file()


def test_sign_out_keeps_another_login_and_removes_a_second_copy(old_file, fixed_file, amazon):
    write_plain(old_file)
    write_plain(fixed_file, refresh_token="Atnr|other")
    messages = []
    assert make_module(messages).sign_out() is True
    assert amazon.calls == [(login_data()["refresh_token"], False)]
    assert not old_file.exists() and fixed_file.is_file()
    assert len(messages) == 1 and f"Another login is still stored in {fixed_file}" in messages[0]

    messages.clear()
    write_plain(old_file)
    write_plain(fixed_file)
    assert make_module(messages).sign_out() is True
    assert not old_file.exists() and not fixed_file.exists()
    assert len(messages) == 1 and "nother login" not in messages[0]


def test_sign_out_reports_a_login_that_came_meanwhile(program, fixed_file, amazon, monkeypatch):
    path = program / "config" / "mine.json"
    write_plain(path)
    real = audible.Authenticator.deregister_device

    def slow(self, **kwargs):
        write_plain(path, refresh_token="Atnr|newer")  # another program signs in while Amazon answers
        return real(self, **kwargs)

    monkeypatch.setattr(audible.Authenticator, "deregister_device", slow)
    messages = []
    assert make_module(messages, auth_file="./config/mine.json").sign_out() is True
    assert path.is_file() and f"Another login is still stored in {path}" in messages[0]


def sign_out_error():
    with pytest.raises(ModuleError, match="You are signed out .*could not be deleted.*delete it yourself") as error:
        make_module([]).sign_out()
    return str(error.value)


@pytest.mark.parametrize("stuck", ["old", "new", "both"])
def test_sign_out_tries_both_files_and_names_what_is_left(old_file, fixed_file, amazon, monkeypatch, stuck):
    """Regression (review): it stopped at the first file, and the next start used the second copy."""
    write_plain(old_file)
    write_plain(fixed_file)
    kept = {"old": [old_file], "new": [fixed_file], "both": [old_file, fixed_file]}[stuck]
    real = os.remove
    monkeypatch.setattr(os, "remove", lambda path: refuse() if Path(path) in kept else real(path))
    message = sign_out_error()
    for path in (old_file, fixed_file):
        assert path.exists() is (path in kept) and (str(path) in message) is (path in kept)


def test_sign_out_names_the_damaged_file_and_not_the_deleted_one(old_file, fixed_file, amazon):
    write_plain(old_file)
    fixed_file.parent.mkdir()
    fixed_file.write_text("damaged")
    message = sign_out_error()
    assert not old_file.exists() and str(old_file) not in message and str(fixed_file) in message


def test_sign_out_names_another_login_also_if_a_file_is_stuck(old_file, fixed_file, amazon, monkeypatch):
    write_plain(old_file)
    write_plain(fixed_file, refresh_token="Atnr|other")
    monkeypatch.setattr(os, "remove", refuse)
    message = sign_out_error()
    assert str(old_file) in message and f"Another login is still stored in {fixed_file}" in message


@pytest.mark.parametrize("moved", [False, True])
def test_sign_out_removes_the_leftover_of_a_killed_program(old_file, fixed_file, amazon, moved):
    write_plain(old_file)
    write_plain(fixed_file)
    if moved:
        old_file.write_bytes(NOTE)
    leftovers = [path.parent / ".audible-auth-a.tmp" for path in (old_file, fixed_file)]
    for leftover in leftovers:
        leftover.write_text(MARKER)
        os.utime(leftover, (1, 1))
    assert make_module([]).sign_out() is True
    assert names(old_file.parent) == names(fixed_file.parent) == []


def test_sign_out_names_the_file_it_could_not_delete(old_file, fixed_file, amazon, monkeypatch):
    write_plain(fixed_file)
    monkeypatch.setattr(auth_store.os, "remove", refuse)
    message = sign_out_error()
    assert str(fixed_file) in message and "in use" in message and str(old_file) not in message


def test_sign_out_with_an_unreadable_file_names_the_way_out(fixed_file, amazon):
    fixed_file.parent.mkdir()
    fixed_file.write_text("damaged")
    with pytest.raises(ModuleError, match="Remove the device in your Amazon account"):
        make_module([]).sign_out()
    assert amazon.calls == [] and fixed_file.is_file()


def test_failed_protection_is_still_reported(old_file, monkeypatch):
    write_plain(old_file)
    monkeypatch.setattr("audiblebooks.interface.system_cipher", RefusingCipher)
    messages = []
    assert load(messages) == login_data()
    assert "could not be moved" in messages[0] and "could not be protected" in messages[1]
