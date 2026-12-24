# orpheusdl-audible

OrpheusDL module: Audible books from the own library as MP3 per chapter. Used by OrpheusDL-GUI (`modules/audiblebooks`).

- `audible_api.py`: Audible API (library, authors, chapters, licence, PDF link). No OrpheusDL imports.
- `cutter.py`: download, ffmpeg decrypt, chapter cut (MP3, padded past the core's 100 KB check) or whole book (m4b).
- `auth_store.py`: login file, encrypted with DPAPI on Windows, mode 600 elsewhere; converts old plain files.
- `login_place.py`: default place of that file in the user profile; moves old logins there and leaves a note at the old path, because OrpheusDL-GUI (`_audible_has_auth_file`) only checks that a file exists there.
- `interface.py`: OrpheusDL glue (ModuleInterface, module_information). `sign_out()` removes the device at Amazon: only on the user's request, never call it from other code.
- Folder name in OrpheusDL must be `audiblebooks`, never `audible` (gui.py puts `modules/` first on sys.path, so `audible` would hide the lib). The GUI derives the folder from its platform name lowercased without spaces: "Audible Books" → `audiblebooks`.
- Tests: `ORPHEUSDL_CORE=<OrpheusDL checkout> .venv/Scripts/python -X utf8 -m pytest -q` (needs ffmpeg/ffprobe on PATH).
- Core quirk: files < 100 KB are dropped as broken; e2e tests need longer audio.
