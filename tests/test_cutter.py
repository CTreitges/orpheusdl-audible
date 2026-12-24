"""ChapterCutter with real ffmpeg; only the download is replaced by a generated tone."""

import os
import shutil
import subprocess

import pytest

from audiblebooks.audible_api import AudibleError, Chapter, License
from audiblebooks.cutter import CACHE_MAX_AGE_SECONDS, CORE_MIN_FILE_BYTES, ChapterCutter, run_ffmpeg

ASIN = "B000000001"
INTRO = Chapter(0, "Intro", 0, 10_000)
CUT_OFF = Chapter(1, "Cut off", 10_000, 60_000)
MISSING = Chapter(2, "Missing", 70_000, 60_000)
MISSING_SHORT = Chapter(3, "Dedication", 130_000, 3_000)
CHAPTERS = [INTRO, CUT_OFF, MISSING, MISSING_SHORT]


@pytest.fixture(scope="module")
def tone(tmp_path_factory):
    """Makes a "book" of the given length; later calls reuse it."""
    folder = tmp_path_factory.mktemp("tones")

    def make(seconds):
        path = folder / f"{seconds}.m4a"
        if not path.exists():
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            f"sine=frequency=440:duration={seconds}", "-c:a", "aac", str(path)], check=True)
        return path

    return make


@pytest.fixture
def cutter_for(tmp_path):
    """A cutter whose n-th download delivers the n-th source (the last one repeats)."""
    def make(*sources):
        downloads = []

        def download(url, target):
            source = sources[min(len(downloads), len(sources) - 1)]
            downloads.append(url)
            if isinstance(source, Exception):
                raise source
            shutil.copyfile(source, target)

        clock = [1_000_000.0]
        cutter = ChapterCutter(cache_dir=str(tmp_path / "cache"), downloader=download, now=lambda: clock[0])
        cutter.downloads, cutter.clock = downloads, clock
        return cutter

    return make


def _license():
    return License("https://cdn.invalid/book", None, None)


def _cut(cutter, chapter):
    return cutter.cut(ASIN, chapter, len(CHAPTERS), _license)


@pytest.mark.parametrize("chapter", [CUT_OFF, MISSING, MISSING_SHORT], ids=lambda c: c.title)
def test_incomplete_chapter_is_an_error_and_leaves_no_file(cutter_for, tone, chapter):
    cutter = cutter_for(tone(15))
    with pytest.raises(AudibleError, match=f"Chapter {chapter.index + 1} is incomplete, only [05] of"):
        _cut(cutter, chapter)
    assert os.listdir(cutter.cache_dir) == [f"{ASIN}.m4a"]


def test_retry_after_a_broken_download_gets_a_new_copy(cutter_for, tone):
    cutter = cutter_for(tone(15), tone(140))
    with pytest.raises(AudibleError, match="incomplete"):
        _cut(cutter, CUT_OFF)
    assert os.path.getsize(_cut(cutter, CUT_OFF)) >= CORE_MIN_FILE_BYTES
    assert len(cutter.downloads) == 2


def test_a_book_that_stays_short_is_downloaded_twice_at_most(cutter_for, tone):
    cutter = cutter_for(tone(15))
    for chapter in (CUT_OFF, MISSING, MISSING_SHORT):
        with pytest.raises(AudibleError, match="incomplete"):
            _cut(cutter, chapter)
    assert len(cutter.downloads) == 2


def test_a_failing_second_download_is_not_repeated_for_every_chapter(cutter_for, tone):
    cutter = cutter_for(tone(15), OSError("connection reset"))
    with pytest.raises(AudibleError, match="incomplete"):
        _cut(cutter, CUT_OFF)
    with pytest.raises(OSError):
        _cut(cutter, MISSING)
    for chapter in (MISSING, MISSING_SHORT):
        with pytest.raises(AudibleError, match="incomplete"):
            _cut(cutter, chapter)
    assert os.path.isfile(_cut(cutter, INTRO))  # still in the old copy
    assert len(cutter.downloads) == 2


def test_a_broken_book_does_not_stick_forever(cutter_for, tone):
    cutter = cutter_for(tone(15), tone(15), tone(140))
    for _ in range(3):
        with pytest.raises(AudibleError, match="incomplete"):
            _cut(cutter, CUT_OFF)
    assert len(cutter.downloads) == 2
    cutter.clock[0] += CACHE_MAX_AGE_SECONDS + 1
    with pytest.raises(AudibleError, match="incomplete"):
        _cut(cutter, CUT_OFF)
    assert os.path.isfile(_cut(cutter, CUT_OFF))


def test_unreadable_book_is_downloaded_again(cutter_for, tone, tmp_path):
    """Audio data cut off in the middle: ffmpeg itself fails for the chapters behind."""
    broken = tmp_path / "broken.m4a"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-i", str(tone(140)), "-c", "copy",
                    "-movflags", "+faststart", str(broken)], check=True)
    broken.write_bytes(broken.read_bytes()[: broken.stat().st_size // 2])
    cutter = cutter_for(broken, tone(140))
    with pytest.raises(AudibleError):
        _cut(cutter, MISSING)
    assert os.path.isfile(_cut(cutter, MISSING))
    assert len(cutter.downloads) == 2


def test_tiny_chapters_are_not_checked(cutter_for, tone):
    assert os.path.isfile(_cut(cutter_for(tone(140)), Chapter(1, "Mark", 10_000, 5)))


def test_error_message_names_the_cause_instead_of_the_progress(monkeypatch):
    log = "Decode error rate 1 exceeds maximum\nConversion failed!\nsize=1KiB time=00:00:01.00 speed=1x\n"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", log))
    with pytest.raises(AudibleError) as error:
        run_ffmpeg(["ffmpeg"])
    assert "Decode error rate" in str(error.value) and "time=" not in str(error.value)


def test_complete_chapters_pass_and_small_time_differences_are_fine(cutter_for, tone):
    cutter = cutter_for(tone(140))
    last = Chapter(4, "Last", 133_000, 10_000)  # 7 of 10 seconds are there
    for chapter in CHAPTERS + [last]:
        path = cutter.cut(ASIN, chapter, 5, _license)
        assert os.path.getsize(path) >= CORE_MIN_FILE_BYTES
    assert len(cutter.downloads) == 1


def test_whole_book_is_checked_too(cutter_for, tone):
    cutter = cutter_for(tone(15), tone(140))
    with pytest.raises(AudibleError, match="Book is incomplete"):
        cutter.whole_book(ASIN, "Title", CHAPTERS, _license)
    assert os.listdir(cutter.cache_dir) == [f"{ASIN}.m4a"]
    assert os.path.isfile(cutter.whole_book(ASIN, "Title", CHAPTERS, _license))
