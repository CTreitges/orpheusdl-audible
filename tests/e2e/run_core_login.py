"""E2E: the real OrpheusDL core loads the module with its default settings; an old login moves, then sign-out.

Amazon is faked. Started by test_core_e2e.py like run_core_download.py, with a made-up user profile.
"""
import json
import os
import sys

sys.path.insert(0, os.getcwd())

import audible  # noqa: E402
from orpheus.core import Orpheus  # noqa: E402

audible.Authenticator.deregister_device = lambda self, deregister_all: {"response": {"success": {}}}

module = Orpheus().load_module("audiblebooks")
before = os.path.isfile("config/audible-auth.json")
module.api()
moved = {"path": module._login_store().path, "old_file": open("config/audible-auth.json", encoding="utf-8").read()}

# The command from the README.
Orpheus().load_module("audiblebooks").sign_out()
print("RESULT " + json.dumps({
    **moved, "before": before, "left": [os.path.exists("config/audible-auth.json"), os.path.exists(moved["path"])]}))
