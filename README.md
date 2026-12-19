# `.m4b` Audiobook Converter

Convert the audio files in one folder into one `.m4b` audiobook with chapters, cover art, and iTunes `ilst` metadata, or edit the metadata of an existing `.m4b`.

## Install

Requires Python 3.11 or newer. FFmpeg (including ffprobe) is required for conversion and `.m4b` chapter changes. Metadata-only `.m4b` edits work without it. Existing chapters are preserved when they cannot be inspected.

## Convert a book

Run from the folder containing the audio:

```sh
cd '/path/to/Author - Book Title'
m4b-convert
```

Or pass a folder explicitly:

```sh
m4b-convert '/path/to/Author - Book Title'
```

For development, without a global install:

```sh
uv run --project '/path/to/m4b-converter' m4b-convert '/path/to/book'
```

The program scans every file for tags, recording identifiers, embedded chapters, and disc/track numbers before lookup. It validates local metadata and chapter files, resolves the cover, then prints the book metadata. If several editions match, choose a numbered result; Enter selects the first. The metadata preview offers:

- `a`: accept and convert.
- `e`: edit every field in turn. At each field, Enter keeps the current value, `e` prompts for a new terminal value, `d` deletes it, and `v` opens Vim with the full current value. Use Vim for multiline descriptions; `:wq` saves and returns to the next field. `:q!` leaves an unsaved edit unchanged.
- `s`: search for a different title or author.
- `q`: quit.

After the last field, the program prints the final metadata. Enter continues to chapter review, `e` starts another pass using your updated values, and `q` cancels. Descriptions show at most three wrapped lines followed by a count such as `(12 lines hidden)` in previews and editing prompts. The full text is retained for Vim, JSON, and the audiobook.

The output is `Book Title.m4b` in the input folder. If the title is unset, the folder name supplies the filename without adding a title tag. Use `--output '/path/to/book.m4b'` to change it. Existing output files require `--overwrite`; they are replaced only after conversion succeeds. Temporary files are removed on errors or `Ctrl-C`.

## Edit an existing M4B

Pass an M4B file instead of a folder:

```sh
m4b-convert audiobook.m4b
```

This opens the same field-by-field editor using the file's current tags and local sidecar overrides. Enter keeps a field, `e` edits in the terminal, `d` deletes, and `v` opens Vim. After the final metadata review, Enter continues to chapter review; `e` edits again and `q` cancels. Descriptions are truncated only for display.

Metadata-only updates do not re-encode or remux the audio. Chapter review defaults to keeping existing chapters; API chapters are fetched only with `f` or `--fetch-chapters`. Choosing manual or API chapters replaces the old chapter map. `n` or `--no-chapters` removes it. Chapter changes remux the container with stream copy, preserving encoded audio packets, the main cover, and the original `ilst` tags before applying your tag edits. Related old chapter tracks are removed, including linked chapter artwork when present; creating chapter artwork is not supported yet. The filename stays the same even if you change the title.

Existing artwork appears as `Embedded cover`. Keep it with Enter, remove it with `d`, or replace it by editing the value to an image path or URL. Relative paths are resolved beside the `.m4b`. Multiple embedded images are preserved when the cover is unchanged.

Updates are prepared on a temporary copy beside the destination and replace the file only after saving succeeds. Allow disk space for one additional copy of the `.m4b`. Cancelling or a failed save leaves the original file intact.

```sh
m4b-convert audiobook.m4b --preview
m4b-convert audiobook.m4b --output updated.m4b
m4b-convert audiobook.m4b --metadata changes.json --yes
m4b-convert audiobook.m4b --cover cover.jpg --yes
m4b-convert audiobook.m4b --cover '' --yes
m4b-convert audiobook.m4b -m metadata.toml -c chapters.txt -i cover.jpg
m4b-convert audiobook.m4b -c chapters.txt --yes
m4b-convert audiobook.m4b --fetch-chapters
m4b-convert audiobook.m4b --no-chapters --yes
```

`--output` saves an updated copy instead of replacing the input. An existing separate output requires `--overwrite`. `--metadata`, `--save-metadata`, and `--env-file` also work in file mode. Saved metadata uses `Embedded cover` as a marker for artwork already in the `.m4b`; it is not an external cover filename. Audio encoding and book-metadata search options apply to folder conversion.

## File order and chapters

Only files directly inside the folder are included. No recursion or multiple-book processing. Supported extensions: `.mp3`, `.mp2`, `.flac`, `.wav`, `.m4a`, `.aac`, `.ogg`, `.opus`, `.aif`, `.aiff`, `.wma`, `.ape`, `.wv`, and `.mka` (depending on the codecs available for FFmpeg).

Recognized numbering patterns include:

```text
Book Disc 01 (01).mp3
Book CD1 Track 02.mp3
Book Chapter 1.mp3
Chapter 02 - A title.flac
01 - Opening.wav
02 - Another title.mp3
Book 001.mp3
01-01.mp3
01-02.mp3
```

Complete, unique disc/track tags can supply the order. Otherwise all filenames must match one pattern. Numeric ordering handles unpadded numbers correctly. Disc numbers sort before track numbers. Duplicate numbers and inconsistent names produce an error; a single input file is accepted. Consistent numeric templates with up to two varying number positions are also supported. Missing numbers produce a warning. Conflicting tag and filename orders require an explicit `--order tags` or `--order filename` choice.

Chapter priority is manual file, usable embedded chapters, compatible API chapters, file boundaries, then no chapters. `.mp3` `CHAP` frames provide titles and millisecond timestamps; `CTOC` supplies navigation order and nested references. Missing tables of contents fall back to timestamp order with a warning; broken references and invalid timestamps are reported. M4B/M4A chapters are read through ffprobe. Partial embedded lists are shown but require explicit confirmation.

Chapter review lists each source with its count, duration, warnings, and a short preview. Enter accepts the recommended source; a number selects another source. `v` displays all lists, `f` fetches API chapters, `n` uses no chapters, and `q` quits. There is no interactive chapter editor. API mismatches require typing `yes` after selecting that source and still must pass timestamp validation. `--yes` never selects a mismatched API list automatically. A stripped single `.mp3` without a suitable chapter source becomes a book without chapters.

API chapter lookup uses the chosen ASIN or recording identifier. Sources show the provider, upstream source when available, ASIN, region, and narrator. The `auto` provider tries Libex, recording-specific AudioSilo chapters, then Audnexus when earlier providers have no usable response. Runtime, embedded identifier, chapter count, and available local boundaries are compared. Even the same ASIN can have different chapter timelines. Chapters are fetched after metadata approval so an edited identifier is used.

For file-boundary fallback, a meaningful track title is used when available; numeric or repeated book titles fall back to filenames. Embedded chapters in split files are rebased using the exact decoded length of each preceding file. End times are derived from the next marker and the final audio length. Any padding already present in split `.mp3`s remains part of their audio; the program does not stretch the timeline to force it to match another recording.

Tracks are decoded in order into one continuous AAC encoder, including mixed codecs and sample rates, so encoding each track does not add separate AAC padding at every boundary. PCM is streamed rather than saved to disk. A final lossless remux adds chapters; metadata and artwork are then written into `ilst` with Mutagen.

Default audio: AAC at 96 kb/s, mono when all inputs are mono, otherwise stereo; sample rate follows the inputs up to 48 kHz. Use `--bitrate 128k`, `--channels 1`, or `--sample-rate 44100` to override. Allow disk space for approximately two copies of the output during finalization.

## Local overrides

Place these files directly beside the audio files, or pass their paths explicitly.

```text
Book/
  01.mp3
  02.mp3
  metadata.toml
  cover.jpg
  chapters.txt
```

### `metadata.toml`

`metadata.toml` is discovered automatically and skips the book-metadata API lookup. During conversion its provided values are authoritative: omitted fields stay unset. During existing `.m4b` editing it acts as a patch: omitted tags remain unchanged, and empty strings clear fields. The usual editor remains available.

Use the [Frankenstein example](examples/metadata.toml). `-m` / `--metadata` selects a `.toml` or `.json` file explicitly.

| Keys                                                                      | Values                                                                  |
| ------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| `title`, `subtitle`, `author`, `narrator`                                 | Strings                                                                 |
| `sort_title`, `sort_album`, `sort_author`                                 | Strings                                                                 |
| `series`, `book_number`                                                   | Strings; book numbers can contain decimals or ranges                    |
| `description`, `genre`, `language`                                        | Strings; descriptions may be multiline                                  |
| `publisher`, `publication_date`, `original_publication_date`, `copyright` | Strings; dates use ISO 8601 precision from year through timestamp       |
| `isbn`, `asin`, `cover`, `source`                                         | Strings; `source` optionally overrides the recorded metadata provenance |
| `abridged`                                                                | A `.toml` boolean, or the strings `yes`, `no`, `unknown`, or empty      |

Native `.toml` dates/datetimes are also accepted. Relative `.toml` cover paths resolve against the configuration file's directory. A manual metadata file skips only book metadata lookup; chapter lookup is separate and can use its ASIN. Supplying `chapters.txt` skips that lookup too. `--provider none` disables all automatic API lookup. `f` and `--fetch-chapters` explicitly request it even with that setting.

### Main cover

Cover priority is `-i` / `--cover`, a metadata-file cover override, local `cover.jpg` / `cover.jpeg` / `cover.png`, embedded artwork, then API artwork. `folder.jpg` and `folder.png` also work. Names are case insensitive. An explicit empty cover value disables artwork.

If no local cover exists, embedded `.mp3`, `.mp4`, or `.flac` artwork is checked. A front-cover image is preferred, with other valid `.jpeg`/`.png` images as fallback. Extraction errors are reported. When no cover is available, interactive mode offers a cover-only API lookup: Enter fetches, `s` skips, and `q` quits. Only the image is applied; manual metadata is retained. `--yes`, `--preview`, and `--provider none` do not implicitly fetch a missing manual cover. Artwork must be `.jpeg` or `.png` and no larger than 20 MB.

### chapters.txt

The supported import format is UTF-8 timestamp followed by title:

```text
00:00:00.000 Opening Credits
00:00:38.000 Volume 1
00:00:39.960 Letter I
```

Short forms such as `0:38`, `8:02.493`, and `1:04:03.64` are accepted. Timestamps have microsecond precision and are absolute positions in the complete assembled book. The first must be zero; subsequent starts must be unique, increasing, and before the end of the audio. The next start determines each end, with the final end taken from the audio. Blank lines, a UTF-8 BOM, and lines beginning with `#` are allowed.

Automatic discovery checks `chapters.txt` and `<audio-stem>.chapters.txt` for one input file, or `<folder-name>.chapters.txt` for multiple files. If multiple files match, use `-c` / `--chapters` to select one. Invalid manual files are errors, with no silent fallback to API chapters. `--no-chapters` overrides automatic discovery. Only this text format is imported; CUE and FFmetadata imports and chapter artwork are outside the current scope. FFmetadata is used internally by FFmpeg, not as a public input format.

## Metadata services

The default `auto` provider searches [Libex](https://github.com/LibexHQ/Libex) first, using its public instance at `https://libexdb.com`. It supports title/author searches and audiobook-specific details including narrators, series position, publisher, ISBN, release date, and full descriptions. **No API key or account is required.**

If Libex has no results or is unavailable, the program tries [AudioSilo Meta](https://meta.audiosilo.app/docs/api). Its public catalogue also requires **no API key**. Its Audiobookshelf-compatible endpoint supplies recording-level matches and retains attribution on community descriptions.

[Audnexus](https://audnex.us/) supplies an additional fallback for chapter lookup. [iTunes Search](https://performance-partners.apple.com/search-api) is not used.

Matching uses the folder name (`Author - Title`), existing file tags, or `--query` and `--author` overrides. Results are ranked by title, author, and recording duration. Metadata is never proof of the exact edition; review it before accepting. Unavailable services fall back to local metadata and interactive editing. `--provider none` skips all metadata lookups.

The cover field can be edited to a local path or an HTTP(S) URL. Relative CLI/editor cover paths resolve inside the audio folder. To omit it, clear the cover field or use `--cover ''`.

The embedded fields are:

| Metadata                                                                                               | MP4 atom                            |
| ------------------------------------------------------------------------------------------------------ | ----------------------------------- |
| Title and album                                                                                        | `©nam`, `©alb`                      |
| Author and album artist                                                                                | `©ART`, `aART`                      |
| Narrator                                                                                               | `©wrt`, freeform `NARRATOR`         |
| Description                                                                                            | `desc`, `ldes`                      |
| Publication date, genre, copyright                                                                     | `©day`, `©gen`, `cprt`              |
| Sort title, album, author                                                                              | `sonm`, `soal`, `soar`              |
| Series                                                                                                 | `©grp`, freeform `SERIES`           |
| Book number                                                                                            | freeform `SERIES-PART`              |
| Cover                                                                                                  | `covr`                              |
| Audiobook media kind                                                                                   | `stik = 2`                          |
| Subtitle, publisher, language, ISBN, ASIN, abridged status, original publication date, metadata source | freeform tags in `com.apple.iTunes` |

Narrator and series do not have universally supported dedicated iTunes atoms. The program writes both common standard fields and descriptive freeform tags; display support varies by player. A subtitle is kept separately from the title. Publication date means the audiobook release date supplied by the catalogue; original publication date is a separate, manually editable field. Unknown values stay empty.

## Settings and other commands

No `.env` is necessary. Copy `.env.example` to `.env` if you want to change defaults. Settings load from the book folder, current working directory, and source checkout (in that priority), with existing environment variables taking precedence. Use `--env-file /path/to/.env` to load only a specific file. Command-line options override settings.

```dotenv
M4B_METADATA_PROVIDER=auto
M4B_REGION=us
M4B_BITRATE=96k
M4B_LIBEX_URL=https://libexdb.com
M4B_AUDIOSILO_URL=https://meta.audiosilo.app
M4B_HTTP_TIMEOUT=20
```

```sh
m4b-convert --preview
m4b-convert --query 'Book Title' --author 'Author Name'
m4b-convert --asin B002V1NN7I
m4b-convert --provider audiosilo
m4b-convert --provider none
m4b-convert --save-metadata book.json
m4b-convert --metadata book.json
m4b-convert --metadata book.json --yes
```

`--preview` prints metadata, chapter-source summaries, and input file order without converting or downloading artwork. `--yes` skips approval prompts and uses the highest-priority compatible chapter source; previews and source warnings are still printed. Otherwise, approve metadata first, then press Enter or choose a source at chapter review.

`--save-metadata` writes accepted metadata to a `.json` file before conversion or file editing. `.json` keys use the same field names as `.toml`; `.json` values must be strings. The interactive editor remains available.
