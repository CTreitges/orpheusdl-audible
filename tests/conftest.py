"""Makes the OrpheusDL core (`utils.models`) and this repo as package `audiblebooks` importable.

ORPHEUSDL_CORE points at a checkout of bascurtiz/OrpheusDL (the CI clones it).
"""

import importlib.util
import os
import sys
from pathlib import Path

import audible
import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = os.environ.get("ORPHEUSDL_CORE")

if not CORE or not (Path(CORE) / "utils" / "models.py").is_file():
    raise pytest.UsageError("Set ORPHEUSDL_CORE to a checkout of https://github.com/bascurtiz/OrpheusDL")

sys.path.insert(0, CORE)
_spec = importlib.util.spec_from_file_location(
    "audiblebooks", REPO / "__init__.py", submodule_search_locations=[str(REPO)]
)
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["audiblebooks"] = _pkg
_spec.loader.exec_module(_pkg)


@pytest.fixture(autouse=True)
def user_profile(tmp_path_factory, monkeypatch):
    """The login in the real user profile is out of reach of every test, and none may sign in or out unasked."""
    home = tmp_path_factory.mktemp("profile")
    monkeypatch.setenv({"win32": "LOCALAPPDATA", "darwin": "HOME"}.get(sys.platform, "XDG_CONFIG_HOME"), str(home))
    monkeypatch.setattr(audible.Authenticator, "deregister_device",
                        lambda self, **kwargs: pytest.fail("must not sign out at Amazon"))
    monkeypatch.setattr(audible.Authenticator, "from_login_external",
                        classmethod(lambda cls, **kwargs: pytest.fail("must not sign in at Amazon")))
    return home
