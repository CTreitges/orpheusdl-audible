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
| `auth_file` | `./config/audible-auth.json` | Registered device; created on the first login, protected (see below) |
| `mp3_bitrate` | `128k` | MP3 bitrate per chapter |
| `output_format` | `mp3` | `mp3`: one MP3 per chapter (re-encoded, plays everywhere). `m4b`: the whole book as one `.m4a` with chapter marks, original audio (no re-encoding), saved as `<author> - <title>.m4a` |

## Use

- Search with type **album** (title, author, narrator or series; searches your library, every hit is a book)
  or type **artist** (your authors; open one to see their books).
- Links: a book (`https://www.audible.de/pd/…/B0…`), one chapter (`…/pd/<ASIN>?chapter=<index>`, 0-based),
  your whole library (`https://www.audible.de/library/titles`), the books of one author in your library
  (`…/library/titles?author=<author id>` or an author page `…/author/<name>/<ASIN>`).
- Companion PDFs are saved as `Booklet.pdf` in the book's folder when Audible has one. Only for a single book
  in `mp3` mode: author and library downloads skip them (the signed link expires before the core gets to
  later books), and `m4b` books share one folder.
- Multi-part books download as one book.
- First use: the Amazon login opens in the browser. After signing in you see a "not found" page;
  copy its address into the dialog (GUI) or the console. The device is then stored in `auth_file`.
- On Windows `auth_file` is encrypted for your Windows account (DPAPI): copied to another account or
  computer it cannot be read, and other programs (audible-cli) cannot use it either. On Linux and macOS it is
  a plain file that only your user can read (mode 600), if the file system supports access rights.
  A plain file from an older version is converted on the first use. If that fails, the login keeps working,
  the file stays as it is and a message names the reason, at the latest with the next download.
- If the file is damaged or belongs to another account, delete it and sign in again. The same goes for
  returning to an older version of this module, which cannot read the encrypted file.
- Copies of the old plain file (backups) still give access to your Amazon account. To make them useless,
  remove the device in your Amazon account.
- The book is downloaded and decrypted once with the key from your account's licence, then cut into chapters.
  The decrypted copy sits in the temp folder `orpheusdl-audible` and is removed when all chapters are cut,
  when the module is used again after 30 minutes without use, or when the app closes.

Only books you own can be downloaded (Plus catalogue titles while the subscription runs). OrpheusDL
treats files under 100 KB as broken, so very short chapters get empty tag space added. Podcasts are not
supported.

## Tests

```
ORPHEUSDL_CORE=/path/to/OrpheusDL python -m pytest -q
```
