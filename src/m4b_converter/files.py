import json
import math
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen import MutagenError
from mutagen.id3 import ID3, ID3NoHeaderError

from .chapters import SECOND, validate_chapters
from .models import AudioFile, ChapterMark, ConversionError, Metadata

ID3_FIELDS = {
    "TCOM": "narrator",
    "TPUB": "publisher",
    "TLAN": "language",
    "TCOP": "copyright",
    "TDOR": "originaldate",
    "TSOT": "sort_title",
    "TSOA": "sort_album",
    "TSOP": "sort_author",
}

AUDIO_EXTENSIONS = {
    ".mp3",
    ".mp2",
    ".flac",
    ".wav",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".aif",
    ".aiff",
    ".wma",
    ".ape",
    ".wv",
    ".mka",
}
PATTERNS = (
    (
        "disc and track numbers",
        re.compile(
            r"^(?P<book>.*?)\b(?:disc|disk|cd)\s*(?P<disc>\d+)(?=[\s._(\[-])"
            r"[\s._-]*(?:track\s*)?[\[(]?(?P<track>\d+)[\])]?"
            r"(?:[\s._-]+.*)?$",
            re.I,
        ),
    ),
    (
        "numeric disc and track numbers",
        re.compile(r"^(?P<disc>\d+)[._-](?P<track>\d+)(?:[\s._-]+.*)?$", re.I),
    ),
    (
        "chapter or track labels",
        re.compile(
            r"^(?P<book>.*?)\b(?:chapter|chap|ch|track|part)\s*[._-]?\s*"
            r"(?P<track>\d+)\b.*$",
            re.I,
        ),
    ),
    (
        "leading track numbers",
        re.compile(r"^(?P<track>\d+)(?:[\s._):\]-]+.*)?$", re.I),
    ),
    (
        "trailing track numbers",
        re.compile(r"^(?P<book>.+?)[\s._(\[-]+(?P<track>\d+)[\])]?$", re.I),
    ),
)


def discover_audio(folder: Path) -> list[Path]:
    if not folder.is_dir():
        raise ConversionError(f"Not a folder: {folder}")
    paths = [
        p
        for p in folder.iterdir()
        if p.is_file()
        and not p.name.startswith(".")
        and p.suffix.lower() in AUDIO_EXTENSIONS
    ]
    if not paths:
        raise ConversionError(f"No supported audio files found in {folder}")
    return paths


def order_audio(paths: list[Path]) -> tuple[list[Path], str]:
    if len(paths) == 1:
        return paths, "single audio file"
    for label, pattern in PATTERNS:
        matches = [pattern.fullmatch(p.stem) for p in paths]
        if not all(matches):
            continue
        groups = [m.groupdict() for m in matches if m is not None]
        if len({g.get("book", "").strip(" ._-").casefold() for g in groups}) != 1:
            continue
        keys = [(int(g.get("disc", 0)), int(g["track"])) for g in groups]
        if len(set(keys)) != len(keys):
            raise ConversionError(
                f"Duplicate {label}. Each audio file must have a unique number."
            )
        return [p for _, p in sorted(zip(keys, paths, strict=True))], label

    parts = [re.split(r"(\d+)", p.stem.casefold()) for p in paths]
    scaffold = [tuple(p[::2]) for p in parts]
    if len(set(scaffold)) == 1 and len(parts[0]) > 1:
        keys = [tuple(map(int, p[1::2])) for p in parts]
        varying = sum(len({key[i] for key in keys}) > 1 for i in range(len(keys[0])))
        if varying <= 2 and len(set(keys)) == len(keys):
            return [
                p for _, p in sorted(zip(keys, paths, strict=True))
            ], "consistent numeric pattern"
    raise ConversionError(
        "No consistent numbering pattern found. Use names such as 01 - Title.mp3, "
        "Book Chapter 01.mp3, Book 01.mp3, or Book Disc 01 (01).mp3. "
        "All files must follow the same pattern and have unique numbers."
    )


def probe_audio(path: Path) -> AudioFile:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_streams",
        "-show_format",
        "-show_chapters",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(f"Timed out reading {path.name}") from exc
    if result.returncode:
        raise ConversionError(f"Cannot read {path.name}: {result.stderr.strip()}")
    try:
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        duration = float(stream.get("duration") or data["format"]["duration"])
        rate, channels = int(stream["sample_rate"]), int(stream["channels"])
        if not math.isfinite(duration) or duration <= 0 or rate <= 0 or channels <= 0:
            raise ValueError("Invalid audio properties")
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ConversionError(
            f"No readable audio with a known duration in {path.name}"
        ) from exc
    tags = {
        k.lower(): str(v)
        for k, v in {
            **data.get("format", {}).get("tags", {}),
            **stream.get("tags", {}),
        }.items()
    }
    warnings = []
    if not tags.get("asin"):
        tags["asin"] = tags.get("audible_asin") or tags.get("audible-asin", "")
    marks = []
    if path.suffix.lower() in {".mp3", ".mp2"}:
        try:
            id3 = ID3(path)
        except ID3NoHeaderError:
            id3 = None
        except (OSError, MutagenError) as exc:
            id3 = None
            warnings.append(f"Could not read ID3 tags in {path.name}: {exc}")
        if id3 is not None:
            for key, field in ID3_FIELDS.items():
                if key in id3:
                    tags[field] = str(id3[key])
            for frame in id3.getall("TXXX"):
                key = frame.desc.casefold().replace("_", "-")
                if key in {"audible-asin", "asin"}:
                    tags["asin"] = str(frame)
                elif key in {
                    "series",
                    "series-part",
                    "isbn",
                    "abridged",
                    "originaldate",
                }:
                    tags[key] = str(frame)
            if not tags.get("description"):
                tags["description"] = str(id3.get("TIT3", "")) or tags.get(
                    "comment", ""
                )
            try:
                marks = id3_chapters(id3, round(duration * SECOND), warnings)
            except ConversionError as exc:
                warnings.append(
                    f"Ignoring invalid embedded chapters in {path.name}: {exc}"
                )
    else:
        try:
            marks = [
                ChapterMark(
                    c.get("tags", {}).get("title") or f"Chapter {i}",
                    round(float(c["start_time"]) * SECOND),
                    round(float(c["end_time"]) * SECOND),
                )
                for i, c in enumerate(data.get("chapters", []), 1)
            ]
            if marks:
                validate_chapters(marks, round(duration * SECOND))
        except (ConversionError, ValueError, TypeError, KeyError) as exc:
            warnings.append(f"Ignoring invalid embedded chapters in {path.name}: {exc}")
            marks = []
    title = tags.get("title", "").strip()
    if not title or re.fullmatch(r"[\d\s._/-]+", title):
        title = path.stem
    return AudioFile(path, duration, rate, channels, tags, title, marks, warnings)


def id3_chapters(tags: ID3, duration_us: int, warnings: list[str]) -> list[ChapterMark]:
    frames = {c.element_id: c for c in tags.getall("CHAP")}
    if not frames:
        return []
    tables = {c.element_id: c for c in tags.getall("CTOC")}
    roots = [c for c in tables.values() if int(c.flags) & 2]
    ordered = []

    def visit(identifier: str, ancestors: set[str]):
        if identifier in ancestors or len(ancestors) > 100:
            raise ConversionError("Circular or excessively nested table of contents.")
        if identifier in frames:
            if identifier in ordered:
                raise ConversionError("A chapter is referenced more than once.")
            ordered.append(identifier)
        elif identifier in tables:
            for child in tables[identifier].child_element_ids:
                visit(child, ancestors | {identifier})
        else:
            raise ConversionError("The table of contents refers to a missing chapter.")

    if len(roots) > 1:
        raise ConversionError("Multiple top-level tables of contents.")
    if roots:
        visit(roots[0].element_id, set())
        if not int(roots[0].flags) & 1:
            ordered.sort(key=lambda key: frames[key].start_time)
    else:
        warnings.append(
            "No top-level CTOC; embedded chapters are ordered by timestamp."
        )
        ordered = sorted(frames, key=lambda key: frames[key].start_time)
    marks = []
    for i, key in enumerate(ordered, 1):
        chapter = frames[key]
        title = str(chapter.sub_frames.get("TIT2", "")) or f"Chapter {i}"
        end = chapter.end_time * 1000
        if chapter.end_time == 0xFFFFFFFF:
            end = duration_us
        marks.append(ChapterMark(title, chapter.start_time * 1000, end))
    validate_chapters(marks, duration_us)
    for previous, following in zip(marks, marks[1:], strict=False):
        if abs(previous.end_us - following.start_us) > 100_000:
            warnings.append(
                "Embedded chapter ends contain gaps or overlaps; output uses start markers."
            )
            break
    return marks


def read_audio(paths: list[Path]) -> list[AudioFile]:
    with ThreadPoolExecutor(max_workers=4) as executor:
        audio = list(executor.map(probe_audio, paths))
    titles = Counter(track.chapter_title.casefold() for track in audio)
    if len(audio) > 1:
        for track in audio:
            if titles[track.chapter_title.casefold()] > 1:
                track.chapter_title = track.path.stem
    return audio


def order_scanned(
    audio: list[AudioFile], method: str = "auto"
) -> tuple[list[AudioFile], str]:
    paths = [a.path for a in audio]
    filename_error = None
    try:
        filenames, pattern = order_audio(paths)
    except ConversionError as exc:
        filenames, pattern, filename_error = None, "", exc
    keys = []
    for track in audio:
        number = re.fullmatch(r"(\d+)(?:/\d+)?", track.tags.get("track", "").strip())
        disc = re.fullmatch(r"(\d+)(?:/\d+)?", track.tags.get("disc", "0").strip())
        if number is None or disc is None:
            break
        keys.append((int(disc[1]), int(number[1])))
    tagged = None
    if len(keys) == len(audio) and len(set(keys)) == len(keys):
        tagged = [
            t.path for _, t in sorted(zip(keys, audio, strict=True), key=lambda x: x[0])
        ]
    if method == "tags" and tagged is None:
        raise ConversionError(
            "Complete, unique disc/track tags are required for --order tags."
        )
    if method == "filename" and filenames is None:
        raise filename_error
    if method == "auto" and tagged and filenames and tagged != filenames:
        raise ConversionError(
            "Track tags disagree with filename order. Use --order tags or --order filename."
        )
    selected = tagged if tagged and method != "filename" else filenames
    if selected is None:
        raise filename_error
    by_path = {a.path: a for a in audio}
    ordered = [by_path[p] for p in selected]
    if selected is not tagged:
        if any(t.tags.get("track") for t in audio) and tagged is None:
            ordered[0].warnings.append(
                "Incomplete or duplicate track tags; using filename order."
            )
        sequence = []
        for _, expression in PATTERNS:
            matches = [expression.fullmatch(p.stem) for p in selected]
            if all(matches):
                groups = [m.groupdict() for m in matches]
                if (
                    len({g.get("book", "").strip(" ._-").casefold() for g in groups})
                    == 1
                ):
                    sequence = [
                        (int(g.get("disc", 0)), int(g["track"])) for g in groups
                    ]
                    break
    else:
        sequence = keys
    for disc_number in sorted({d for d, _ in sequence}):
        numbers = {n for d, n in sequence if d == disc_number}
        ordered_numbers = sorted(numbers)
        gaps = [
            (a + 1, b)
            for a, b in zip(ordered_numbers, ordered_numbers[1:], strict=False)
            if b > a + 1
        ]
        missing = []
        total_missing = sum(b - a for a, b in gaps)
        for start, end in gaps:
            missing.extend(range(start, min(end, start + 10 - len(missing))))
            if len(missing) == 10:
                break
        if total_missing:
            ordered[0].warnings.append(
                f"Missing sequence numbers on disc {disc_number or 1}: "
                + ", ".join(map(str, missing[:10]))
                + (" ..." if total_missing > 10 else "")
            )
    return ordered, "disc/track tags" if selected is tagged else pattern


def extract_cover(audio: list[AudioFile]) -> tuple[bytes | None, str, list[str]]:
    from .tags import MAX_COVER_BYTES, cover_format

    warnings = []
    for track in audio:
        try:
            if track.path.suffix.lower() in {".mp3", ".mp2"}:
                try:
                    tags = ID3(track.path)
                except ID3NoHeaderError:
                    continue
                pictures = sorted(tags.getall("APIC"), key=lambda p: p.type != 3)
                images = [p.data for p in pictures]
            else:
                media = MutagenFile(track.path)
                if media is None:
                    continue
                images = list((media.tags or {}).get("covr", []))
                images.extend(
                    p.data
                    for p in sorted(
                        getattr(media, "pictures", []), key=lambda p: p.type != 3
                    )
                )
            for image in images:
                try:
                    if len(image) > MAX_COVER_BYTES:
                        raise ConversionError("Embedded cover exceeds 20 MB.")
                    cover_format(image)
                    return bytes(image), track.path.name, warnings
                except ConversionError as exc:
                    warnings.append(f"Ignoring cover in {track.path.name}: {exc}")
        except (OSError, MutagenError) as exc:
            warnings.append(f"Could not extract cover from {track.path.name}: {exc}")
    return None, "", warnings


def find_cover(folder: Path) -> str:
    names = {p.name.casefold(): p for p in folder.iterdir() if p.is_file()}
    for name in ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png"):
        if name in names:
            return str(names[name])
    return ""


def infer_metadata(folder: Path, audio: list[AudioFile]) -> Metadata:
    tags = {}
    for track in audio:
        for key, value in track.tags.items():
            if value and not tags.get(key):
                tags[key] = value
    title = folder.name
    author = tags.get("album_artist") or tags.get("artist", "")
    if " - " in title:
        folder_author, title = title.split(" - ", 1)
        if not author:
            if "," in folder_author:
                last, first = folder_author.split(",", 1)
                folder_author = f"{first.strip()} {last.strip()}"
            author = folder_author
    else:
        album = re.sub(
            r"\s*(?:disc|disk|cd)\s*\d+\s*$", "", tags.get("album", ""), flags=re.I
        )
        title = album or title
    return Metadata(
        title=title.strip(),
        author=author.strip(),
        narrator=tags.get("narrator") or tags.get("composer", ""),
        description=tags.get("description", ""),
        publisher=tags.get("publisher", ""),
        publication_date=tags.get("date", ""),
        language=tags.get("language", ""),
        genre=tags.get("genre", "Audiobook"),
        copyright=tags.get("copyright", ""),
        cover=find_cover(folder),
        asin=tags.get("asin") or tags.get("AUDIBLE_ASIN", ""),
        isbn=tags.get("isbn", ""),
        series=tags.get("series", ""),
        book_number=tags.get("series-part", ""),
        abridged=tags.get("abridged", "unknown"),
        original_publication_date=tags.get("originaldate", ""),
        sort_title=tags.get("sort_title", ""),
        sort_album=tags.get("sort_album", ""),
        sort_author=tags.get("sort_author", ""),
    )
