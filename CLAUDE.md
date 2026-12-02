# orpheusdl-audible

OrpheusDL module: Audible books from the own library as MP3 per chapter. Used by OrpheusDL-GUI (`modules/audiblebooks`).

- `audible_api.py`: Audible API, licence, download, ffmpeg decrypt + chapter cut. No OrpheusDL imports.
- `interface.py`: OrpheusDL glue (ModuleInterface, module_information).
- Folder name in OrpheusDL must be `audiblebooks`, never `audible` (gui.py puts `modules/` first on sys.path, so `audible` would hide the lib). The GUI derives the folder from its platform name lowercased without spaces: "Audible Books" → `audiblebooks`.
- Tests: `ORPHEUSDL_CORE=<OrpheusDL checkout> .venv/Scripts/python -X utf8 -m pytest -q` (needs ffmpeg/ffprobe on PATH).
- Core quirk: files < 100 KB are dropped as broken; e2e tests need longer audio.
