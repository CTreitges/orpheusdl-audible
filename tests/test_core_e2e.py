"""The real OrpheusDL core downloads a book through this module (only Audible itself is faked)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from conftest import CORE, REPO
from test_auth_store import MARKER, login_data


def _probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:format_tags=title,album,artist,track,composer:stream=codec_name",
         "-of", "default=nw=1", str(path)],
        capture_output=True, text=True, encoding="utf-8", check=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.strip().splitlines())


def _copy_core(tmp_path):
    core = tmp_path / "core"
    shutil.copytree(CORE, core, ignore=shutil.ignore_patterns(".git", "config", "__pycache__"))
    target = core / "modules" / "audiblebooks"
    target.mkdir(exist_ok=True)
    for path in REPO.glob("*.py"):
        shutil.copy(path, target / path.name)
    return core


def _run_script(core, name, *args):
    result = subprocess.run([sys.executable, "-X", "utf8", str(REPO / "tests" / "e2e" / name), *args],
                            cwd=core, capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    return result


def _run_core(tmp_path, *mode):
    out = tmp_path / "out"
    return out, _run_script(_copy_core(tmp_path), "run_core_download.py", str(out), *mode)


def test_core_moves_an_old_login_and_signs_out(tmp_path, user_profile):
    core = _copy_core(tmp_path)
    (core / "config").mkdir()
    (core / "config" / "audible-auth.json").write_text(json.dumps(login_data()), encoding="utf-8")
    output = _run_script(core, "run_core_login.py").stdout
    result = json.loads(output.split("RESULT ", 1)[1])
    assert result["before"] is True and "holds no login" in result["old_file"] and MARKER not in result["old_file"]
    assert user_profile in Path(result["path"]).parents
    assert result["left"] == [False, False]
    assert "could not" not in output and "You are signed out" in output


def test_core_downloads_whole_book_as_m4b_with_chapter_marks(tmp_path):
    out, result = _run_core(tmp_path, "m4b")
    # A one-track album is saved like a single: "<author> - <title>.m4a" in the download folder.
    files = list((out / "music").glob("*.m4a"))
    assert [f.name for f in files] == ["J. R. R. Tolkien - Der Hobbit.m4a"], result.stdout[-2000:]
    info = _probe(files[0])
    audio_codec = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name",
         "-of", "csv=p=0", str(files[0])], capture_output=True, text=True, encoding="utf-8", check=True,
    ).stdout.split()
    assert audio_codec == ["aac"]  # one audio stream, not re-encoded (the chapter marks are a data stream)
    assert abs(float(info["duration"]) - 22.0) < 0.3
    assert info["TAG:album"] == "Der Hobbit"
    chapters = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "csv=p=0", str(files[0])],
                              capture_output=True, text=True, encoding="utf-8", check=True).stdout
    assert "Prolog" in chapters and "Eine unerwartete Gesellschaft" in chapters  # survive the core's tagging
    assert os.listdir(out / "_work" / "cache") == []


def test_core_downloads_book_as_mp3_per_chapter(tmp_path):
    out, result = _run_core(tmp_path)
    album = out / "music" / "J. R. R. Tolkien" / "Der Hobbit"
    files = sorted(p.name for p in album.glob("*.mp3"))
    assert files == ["01. J. R. R. Tolkien - Prolog.mp3",
                     "02. J. R. R. Tolkien - Eine unerwartete Gesellschaft.mp3"], result.stdout[-2000:]

    second = _probe(album / files[1])
    assert second["codec_name"] == "mp3"
    assert abs(float(second["duration"]) - 12.0) < 0.2
    assert second["TAG:title"] == "Eine unerwartete Gesellschaft"
    assert second["TAG:album"] == "Der Hobbit"
    assert second["TAG:track"] == "02/02"
    assert second["TAG:composer"] == "Gert Heidenreich"
    assert os.listdir(out / "_work" / "cache") == []
