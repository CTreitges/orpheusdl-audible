"""E2E: the real OrpheusDL core downloads a fake Audible book (2 chapters) through the module.

Only the Audible API and the CDN download are faked; core, ChapterCutter and ffmpeg are real.
Started by test_core_e2e.py with cwd = a copy of the core that has this module in modules/audiblebooks.
Usage: python -X utf8 run_core_download.py <out_dir> [m4b]
"""
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.getcwd())

from orpheus.core import Orpheus, orpheus_core_download  # noqa: E402
from utils.models import DownloadTypeEnum, MediaIdentification, ModuleModes  # noqa: E402

from modules.audiblebooks.audible_api import Book, Chapter, License  # noqa: E402
from modules.audiblebooks.cutter import ChapterCutter  # noqa: E402

out_dir = os.path.abspath(sys.argv[1])
work = os.path.join(out_dir, "_work")
os.makedirs(work, exist_ok=True)
source = os.path.join(work, "book.m4a")
# Chapters must give MP3s over 100 KB, smaller files are dropped by the core as broken.
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=22",
                "-c:a", "aac", source], check=True)

BOOK = Book(asin="B004V0JJZS", title="Der Hobbit", authors=["J. R. R. Tolkien"], narrators=["Gert Heidenreich"],
            publisher="Hörverlag", release_date="2011-03-14", cover_url=None, runtime_seconds=22)
CHAPTERS = [Chapter(0, "Prolog", 0, 10000), Chapter(1, "Eine unerwartete Gesellschaft", 10000, 12000)]


class FakeApi:
    def book(self, asin): return BOOK
    def chapters(self, asin): return CHAPTERS
    def license(self, asin): return License("https://cdn.invalid/book", None, None)


orpheus = Orpheus()
module = orpheus.load_module("audiblebooks")
module.whole_books = len(sys.argv) > 2 and sys.argv[2] == "m4b"
module._api = FakeApi()
module._cutter = ChapterCutter(cache_dir=os.path.join(work, "cache"),
                               downloader=lambda url, target: shutil.copyfile(source, target))

no_extra_modules = {ModuleModes.lyrics: None, ModuleModes.covers: None, ModuleModes.credits: None}
orpheus_core_download(orpheus, {"audiblebooks": [MediaIdentification(DownloadTypeEnum.album, "B004V0JJZS")]},
                      no_extra_modules, "default", os.path.join(out_dir, "music"))
