# OrpheusDL Audible module

Downloads audiobooks from **your own Audible library** as one MP3 per chapter.
A book is an album, every chapter a track (title, number, author, narrator as composer, cover).

## Install

Clone into the `modules` folder of OrpheusDL under the name `audiblebooks`
(not `audible`: that name would hide the `audible` Python package the module uses):

```
git clone https://github.com/CTreitges/orpheusdl-audible modules/audiblebooks
pip install -r modules/audiblebooks/requirements.txt
```

ffmpeg must be available (OrpheusDL setting `global.advanced.ffmpeg_path`, otherwise `ffmpeg` on PATH).

## Settings (`modules.audiblebooks`)

| Key | Default | Meaning |
|-----|---------|---------|
| `locale` | `de` | Audible marketplace (`de`, `us`, `uk`, `fr`, …) |
| `auth_file` | `./config/audible-auth.json` | Registered device; created on the first login |
| `mp3_bitrate` | `128k` | MP3 bitrate per chapter |

## Use

- Paste a book link (`https://www.audible.de/pd/…/B0…`) or search with type **album** (title, author,
  narrator or series; searches your library, every hit is a book). A link with `?chapter=<index>`
  (0-based) downloads only that chapter.
- First use: the Amazon login opens in the browser. After signing in you see a "not found" page;
  copy its address into the dialog (GUI) or the console. The device is then stored in `auth_file`.
  If that file gets damaged, delete it and sign in again.
- The book is downloaded and decrypted once with the key from your account's licence, then cut into chapters.
  The decrypted copy sits in the temp folder `orpheusdl-audible` and is removed when all chapters are cut,
  when the module is used again after 30 minutes without use, or when the app closes.

Only books you own can be downloaded. Chapters shorter than about 6 seconds are dropped by OrpheusDL
(it treats files under 100 KB as broken). Multi-part books and podcasts are not supported yet.

## Tests

```
ORPHEUSDL_CORE=/path/to/OrpheusDL python -m pytest -q
```
