# orpheusdl-audible

OrpheusDL module: Audible books from the own library as MP3 per chapter. Used by OrpheusDL-GUI (`modules/audible_books`).

- `audible_api.py`: Audible API, licence, download, ffmpeg decrypt + chapter cut. No OrpheusDL imports.
- `interface.py`: OrpheusDL glue (ModuleInterface, module_information).
- Folder name in OrpheusDL must be `audible_books`, never `audible` (gui.py puts `modules/` first on sys.path).
- Tests: `ORPHEUSDL_CORE=<OrpheusDL checkout> .venv/Scripts/python -X utf8 -m pytest -q` (needs ffmpeg/ffprobe on PATH).
- Core quirk: files < 100 KB are dropped as broken; e2e tests need longer audio.
