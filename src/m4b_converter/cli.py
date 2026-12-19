import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import asdict, fields
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv
from mutagen import MutagenError
from mutagen.mp4 import MP4

from .chapters import (
    SECOND,
    assess_api,
    embedded_chapters,
    file_chapters,
    find_chapter_file,
    load_chapters,
    time_text,
    validate_chapters,
)
from .convert import convert
from .files import (
    discover_audio,
    extract_cover,
    find_cover,
    infer_metadata,
    order_scanned,
    probe_audio,
    read_audio,
)
from .metadata import MetadataClient, clean_text, rank_candidates
from .models import (
    METADATA_FIELDS,
    AudioFile,
    ChapterChoice,
    ChapterMark,
    ConversionError,
    Metadata,
)
from .sidecars import load_metadata, metadata_file
from .tags import EMBEDDED_COVER, read_cover, read_tags, update_tags


def say(message: str = "") -> None:
    print(clean_text(message), flush=True)


def ask(prompt: str) -> str:
    try:
        return input(clean_text(prompt) + " ").strip()
    except EOFError as exc:
        raise ConversionError(
            "Input closed. Use --yes to accept metadata without prompts."
        ) from exc


def duration_text(seconds: float) -> str:
    total = round(seconds)
    return f"{total // 3600:02d}:{total // 60 % 60:02d}:{total % 60:02d}"


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Convert an audio folder to M4B or edit an existing M4B's metadata.",
    )
    result.color = False
    result.add_argument(
        "folder",
        nargs="?",
        default=".",
        metavar="PATH",
        help="audio folder or M4B file, default: current folder",
    )
    result.add_argument("-o", "--output", type=Path, help="output M4B path")
    result.add_argument("--query", help="title to search instead of the inferred title")
    result.add_argument(
        "--author", help="author to search instead of the inferred author"
    )
    result.add_argument("--asin", help="fetch a specific Audible ASIN using Libex")
    result.add_argument("--provider", choices=["auto", "libex", "audiosilo", "none"])
    result.add_argument("--region", help="Audible marketplace, default: us")
    result.add_argument(
        "-i", "--cover", help="JPEG/PNG path or URL; an empty string disables cover art"
    )
    result.add_argument(
        "-m",
        "--metadata",
        type=Path,
        help="TOML or JSON metadata; skips automatic metadata search",
    )
    chapter_options = result.add_mutually_exclusive_group()
    chapter_options.add_argument(
        "-c", "--chapters", type=Path, help="timestamp/title chapters.txt override"
    )
    chapter_options.add_argument(
        "--no-chapters", action="store_true", help="write no chapters"
    )
    result.add_argument(
        "--fetch-chapters",
        action="store_true",
        help="fetch API chapters, also in file mode",
    )
    result.add_argument("--order", choices=["auto", "filename", "tags"], default="auto")
    result.add_argument(
        "--save-metadata", type=Path, help="save accepted metadata as JSON"
    )
    result.add_argument(
        "--env-file", type=Path, help="load settings from this .env file"
    )
    result.add_argument("--bitrate", help="AAC bitrate, default: 96k")
    result.add_argument(
        "--sample-rate", type=int, choices=[22050, 24000, 32000, 44100, 48000]
    )
    result.add_argument(
        "--channels", type=int, choices=[1, 2], help="default: preserve mono or stereo"
    )
    result.add_argument(
        "--preview",
        action="store_true",
        help="print metadata and, for folders, file order; then exit",
    )
    result.add_argument(
        "--yes",
        action="store_true",
        help="accept metadata and save or convert without prompts",
    )
    result.add_argument(
        "--overwrite",
        action="store_true",
        help="replace an existing output after success",
    )
    return result


def load_settings(args: argparse.Namespace, folder: Path) -> None:
    if args.env_file:
        if not args.env_file.is_file():
            raise ConversionError(f"Environment file not found: {args.env_file}")
        load_dotenv(args.env_file, override=False)
    else:
        load_dotenv(folder / ".env", override=False)
        load_dotenv(Path.cwd() / ".env", override=False)
        project = Path(__file__).resolve().parents[2]
        if (project / "pyproject.toml").is_file():
            load_dotenv(project / ".env", override=False)
    args.provider = args.provider or os.getenv("M4B_METADATA_PROVIDER", "auto")
    if args.provider not in {"auto", "libex", "audiosilo", "none"}:
        raise ConversionError(
            "M4B_METADATA_PROVIDER must be auto, libex, audiosilo, or none."
        )
    args.region = args.region or os.getenv("M4B_REGION", "us")
    if args.region not in {
        "us",
        "uk",
        "ca",
        "au",
        "de",
        "fr",
        "it",
        "es",
        "jp",
        "in",
        "br",
    }:
        raise ConversionError(
            "Unsupported region. Use us, uk, ca, au, de, fr, it, es, jp, in, or br."
        )
    args.bitrate = args.bitrate or os.getenv("M4B_BITRATE", "96k")
    if (
        not re.fullmatch(r"\d+k", args.bitrate)
        or not 32 <= int(args.bitrate[:-1]) <= 320
    ):
        raise ConversionError("Bitrate must be between 32k and 320k.")
    try:
        args.timeout = float(os.getenv("M4B_HTTP_TIMEOUT", "20"))
        if not math.isfinite(args.timeout) or not 0 < args.timeout <= 300:
            raise ValueError
    except ValueError as exc:
        raise ConversionError(
            "M4B_HTTP_TIMEOUT must be a number between 0 and 300 seconds."
        ) from exc
    if args.save_metadata:
        save_path = args.save_metadata.expanduser().resolve()
        if save_path.suffix.lower() != ".json":
            raise ConversionError("Saved metadata filename must end in .json.")
        args.save_metadata = save_path


def lookup(
    client: MetadataClient,
    local: Metadata,
    audio: list[AudioFile],
    provider: str,
    query: str | None = None,
    author: str | None = None,
    interactive: bool = True,
    purpose: str = "metadata",
) -> Metadata:
    title = query if query is not None else local.title
    author = author if author is not None else local.author
    while True:
        say(f"Searching {purpose} for: {title}")
        candidates, errors = client.search(title, author, provider)
        for error in errors:
            say(error)
        if not candidates:
            say(
                "No metadata matches found. Using local metadata; "
                "fields can be edited before conversion."
            )
            return local
        candidates = rank_candidates(
            candidates, title, author, sum(a.duration for a in audio)
        )
        if len(candidates) == 1 or not interactive:
            selected = candidates[0]
        else:
            for index, candidate in enumerate(candidates, 1):
                book = candidate.metadata
                runtime = (
                    f", {duration_text(candidate.minutes * 60)}"
                    if candidate.minutes
                    else ""
                )
                say(f"{index}. {book.title} | {book.author} | {book.narrator}{runtime}")
            while True:
                answer = ask(
                    "Select a match [1], 0 for local metadata, or s to search again:"
                )
                if answer.lower() == "s":
                    title = ask("Search title:") or title
                    author = ask("Search author (Enter for any):")
                    break
                if answer == "0":
                    return local
                if not answer:
                    answer = "1"
                if answer.isdigit() and 1 <= int(answer) <= len(candidates):
                    selected = candidates[int(answer) - 1]
                    break
                say("Enter a match number, 0, or s.")
            if answer.lower() == "s":
                continue
        metadata = local.overlay(selected.metadata)
        if local.cover:
            metadata.cover = local.cover
        if selected.minutes:
            actual_minutes = sum(a.duration for a in audio) / 60
            if abs(selected.minutes - actual_minutes) > max(10, actual_minutes * 0.1):
                say(
                    f"Recording duration differs: local {duration_text(actual_minutes * 60)}, "
                    f"catalogue {duration_text(selected.minutes * 60)}. Check the selected edition."
                )
        return metadata


def output_path(args: argparse.Namespace, folder: Path, metadata: Metadata) -> Path:
    if args.output:
        path = args.output.expanduser().resolve()
        if path.suffix.lower() != ".m4b":
            raise ConversionError("Output filename must end in .m4b.")
        return path
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", metadata.title or folder.name).strip(
        " ."
    )
    name = (
        name.encode("utf-8")[:200].decode("utf-8", errors="ignore").rstrip(" .")
        or "Audiobook"
    )
    return folder / f"{name}.m4b"


def show_field(key: str, label: str, value: str) -> None:
    display = clean_text(value) or "(empty)"
    if key == "description":
        width = max(1, shutil.get_terminal_size().columns - len(label) - 2)
        lines = [
            wrapped
            for line in display.splitlines()
            for wrapped in (textwrap.wrap(line, width=width) or [""])
        ]
        display = "\n".join(lines[:3])
        hidden = len(lines) - 3
        if hidden > 0:
            display += f"\n({hidden} {'line' if hidden == 1 else 'lines'} hidden)"
    say(f"{label}: {display}")


def show_metadata(metadata: Metadata) -> None:
    say(f"Metadata source: {metadata.source}")
    for key, label in METADATA_FIELDS:
        show_field(key, label, getattr(metadata, key))


def preview(metadata: Metadata, audio: list[AudioFile], output: Path, args) -> None:
    say()
    show_metadata(metadata)
    say(f"Audio files: {len(audio)}")
    say(f"Estimated duration: {duration_text(sum(a.duration for a in audio))}")
    say(
        f"Audio: AAC, {args.bitrate}, {args.sample_rate} Hz, {args.channels} channel(s)"
    )
    say(f"First file: {audio[0].path.name}")
    say(f"Last file: {audio[-1].path.name}")
    say(f"Output: {output}")
    say()


def edit_in_vim(value: str, field: str) -> str:
    vim = shutil.which("vim")
    if vim is None:
        raise ConversionError("Vim is not installed or is not on PATH.")
    try:
        with tempfile.TemporaryDirectory(prefix="m4b-metadata-") as directory:
            path = Path(directory) / f"{field}.txt"
            path.write_text(value, encoding="utf-8")
            result = subprocess.run([vim, "-n", "-i", "NONE", str(path)])
            if result.returncode:
                raise ConversionError(
                    "Vim exited unsuccessfully. The previous value was kept."
                )
            edited = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConversionError(f"Could not edit the field in Vim: {exc}") from exc
    return value if edited == value else edited.removesuffix("\n")


def edit_metadata(metadata: Metadata) -> bool:
    while True:
        for key, label in METADATA_FIELDS:
            show_field(key, label, getattr(metadata, key))
            while True:
                action = ask(
                    "Enter to keep, e to edit, d to delete, or v to edit with Vim:"
                ).lower()
                if not action:
                    break
                if action == "e":
                    setattr(metadata, key, ask(f"New {label.lower()}:"))
                    break
                if action == "d":
                    setattr(metadata, key, "")
                    break
                if action == "v":
                    try:
                        value = edit_in_vim(getattr(metadata, key), key)
                    except ConversionError as exc:
                        say(str(exc))
                        continue
                    setattr(metadata, key, value)
                    break
                say("Press Enter, or enter e, d, or v.")
        say()
        say("Final metadata:")
        show_metadata(metadata)
        say()
        while True:
            action = ask(
                "Press Enter to continue, e to edit again, or q to cancel:"
            ).lower()
            if not action:
                return True
            if action == "q":
                return False
            if action == "e":
                break
            say("Press Enter, or enter e or q.")


def validate_metadata(
    metadata: Metadata,
    *,
    changed: set[str] | None = None,
    require_title: bool = True,
) -> None:
    if require_title and not metadata.title.strip():
        raise ConversionError("Title is required.")
    if (changed is None or "abridged" in changed) and metadata.abridged.lower() not in {
        "yes",
        "no",
        "unknown",
        "",
    }:
        raise ConversionError("Abridged must be yes, no, or unknown.")
    for name in ("publication_date", "original_publication_date"):
        if changed is not None and name not in changed:
            continue
        value = getattr(metadata, name)
        if value:
            try:
                if re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value):
                    date.fromisoformat(
                        value + {4: "-01-01", 7: "-01", 10: ""}[len(value)]
                    )
                elif re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}(?::\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:\d{2})?",
                    value,
                ):
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                else:
                    raise ValueError
            except ValueError as exc:
                raise ConversionError(f"Invalid publication date: {value}") from exc


def make_client(args) -> MetadataClient:
    return MetadataClient(
        os.getenv("M4B_LIBEX_URL", "https://libexdb.com"),
        os.getenv("M4B_AUDIOSILO_URL", "https://meta.audiosilo.app"),
        args.region,
        args.timeout,
    )


def initialize_cover(args, metadata, audio, folder, supplied) -> bytes | None:
    if args.cover is not None:
        metadata.cover = args.cover
        say(f"Using cover override: {metadata.cover or '(disabled)'}")
        return None
    if "cover" in supplied:
        say(f"Using metadata cover: {metadata.cover or '(disabled)'}")
        return None
    local = find_cover(folder)
    if local:
        metadata.cover = local
        say(f"Using {Path(local).name}.")
        return None
    if metadata.cover == EMBEDDED_COVER:
        say("Keeping the embedded M4B cover.")
        return None
    say("No local cover image; checking embedded artwork.")
    cover, name, warnings = extract_cover(audio)
    for warning in warnings:
        say(warning)
    if cover:
        metadata.cover = EMBEDDED_COVER
        say(f"Using embedded cover from {name}.")
    return cover


def offer_cover(args, metadata, audio, supplied) -> bool:
    if metadata.cover or "cover" in supplied or args.cover is not None:
        return True
    if args.preview or args.yes or args.provider == "none":
        say("No cover found; continuing without artwork.")
        return True
    while True:
        action = ask(
            "No cover found. Press Enter to fetch a cover, s to skip, or q to quit:"
        ).lower()
        if action == "q":
            return False
        if action == "s":
            return True
        if not action:
            result = lookup(
                make_client(args), metadata, audio, args.provider, purpose="cover image"
            )
            metadata.cover = result.cover
            if not metadata.cover:
                say("No cover image found; continuing without artwork.")
            return True
        say("Press Enter, or enter s or q.")


def chapter_summary(choices: list[ChapterChoice], full: bool = False) -> None:
    say("Chapter sources:")
    for index, choice in enumerate(choices, 1):
        suffix = "" if choice.eligible else " (requires explicit confirmation)"
        count = str(len(choice.chapters)) if choice.known else "unknown"
        say(f"{index}. {choice.source}: {count} chapters{suffix}")
        if choice.runtime_us:
            say(f"   Timeline duration: {time_text(choice.runtime_us)}")
        for warning in choice.warnings:
            say(f"   Warning: {warning}")
        marks = choice.chapters if full else choice.chapters[:2]
        for mark in marks:
            say(f"   {time_text(mark.start_us)} {mark.title}")
        if not full and len(choice.chapters) > 2:
            say(f"   ({len(choice.chapters) - 2} chapters hidden; v shows all)")


def review_chapters(
    args, metadata, audio, manual, *, editing=False
) -> ChapterChoice | None:
    if args.no_chapters:
        say("Chapters disabled.")
        return ChapterChoice("No chapters", "none")
    duration = round(sum(t.duration for t in audio) * SECOND)
    embedded = embedded_chapters(audio)
    local = embedded or (file_chapters(audio) if len(audio) > 1 else None)
    choices = [manual] if manual else []
    if editing:
        choices.append(
            ChapterChoice(
                "Keep existing chapters",
                "keep",
                embedded.chapters if embedded else [],
                runtime_us=duration,
                known=all(t.chapter_scan_known for t in audio),
            )
        )
    elif embedded:
        choices.append(embedded)

    def fetch():
        provider = args.provider if args.provider != "none" else "auto"
        say("Fetching chapter information.")
        candidate, errors = make_client(args).chapters(metadata, provider)
        for error in errors:
            say(error)
        if candidate is not None:
            assess_api(candidate, audio, manual or local)
            return candidate
        say("No API chapter list found.")
        return None

    if args.fetch_chapters or (
        not editing and manual is None and args.provider != "none"
    ):
        candidate = fetch()
        if candidate:
            choices.append(candidate)
    elif manual:
        say(f"Using {manual.source}; chapter lookup skipped.")
    if not editing and len(audio) > 1:
        choices.append(file_chapters(audio))
    choices.append(ChapterChoice("No chapters", "none"))
    api_requested = args.fetch_chapters
    while True:
        fallback = next((c for c in choices if c.kind == "keep"), choices[-1])
        recommended = next(
            (
                c
                for c in choices
                if c.eligible
                and c.kind != "none"
                and (c.kind != "keep" or c.chapters or not api_requested or not c.known)
            ),
            fallback,
        )
        if editing and not api_requested and manual is None:
            recommended = next(c for c in choices if c.kind == "keep")
        chapter_summary(choices)
        default = choices.index(recommended) + 1
        if args.yes or args.preview:
            say(f"Selected chapters: {recommended.source}.")
            return recommended
        answer = ask(
            f"Press Enter to accept [{default}], select a number, v to view, "
            "f to fetch API chapters, n for no chapters, or q to quit:"
        ).lower()
        if answer == "q":
            return None
        if answer == "v":
            chapter_summary(choices, full=True)
            continue
        if answer == "f":
            api_requested = True
            candidate = fetch()
            if candidate:
                choices = [c for c in choices if c.kind != "api"]
                position = next(
                    (i for i, c in enumerate(choices) if c.kind in {"files", "none"}),
                    len(choices),
                )
                choices.insert(position, candidate)
            continue
        if not answer:
            selected = recommended
        elif answer == "n":
            selected = choices[-1]
        elif answer.isdigit() and 1 <= int(answer) <= len(choices):
            selected = choices[int(answer) - 1]
        else:
            say("Press Enter, choose a chapter source, or enter v, f, n, or q.")
            continue
        if not selected.eligible:
            if (
                ask(
                    "Chapter data does not match. Type yes to use it, or Enter to return:"
                ).lower()
                != "yes"
            ):
                continue
        if selected.chapters:
            try:
                validate_chapters(selected.chapters, duration)
            except ConversionError as exc:
                say(f"Cannot use these chapters: {exc}")
                continue
        say(f"Selected chapters: {selected.source}.")
        return selected


def manual_chapters(args, folder, stem, duration_us):
    if args.no_chapters:
        return None
    path = find_chapter_file(folder, args.chapters, stem)
    if path:
        say(f"Reading chapter file: {path}")
        return load_chapters(path, duration_us)
    return None


def scan_m4b(path: Path, original: Metadata) -> list[AudioFile]:
    if shutil.which("ffprobe"):
        return [probe_audio(path)]
    book = MP4(path)
    marks = []
    chapters = list(book.chapters or [])
    for i, mark in enumerate(chapters):
        end = chapters[i + 1].start if i + 1 < len(chapters) else book.info.length
        marks.append(
            ChapterMark(mark.title, round(mark.start * SECOND), round(end * SECOND))
        )
    say("ffprobe is unavailable; existing chapters will be preserved.")
    return [
        AudioFile(
            path,
            book.info.length,
            book.info.sample_rate,
            book.info.channels,
            {"asin": original.asin},
            original.title or path.stem,
            marks,
            chapter_scan_known=book.chapters is not None,
        )
    ]


def edit_m4b(args: argparse.Namespace, path: Path) -> int:
    if path.suffix.lower() != ".m4b":
        raise ConversionError("Metadata editing requires an .m4b file.")
    if (
        args.bitrate is not None
        or args.sample_rate is not None
        or args.channels is not None
    ):
        raise ConversionError("Audio encoding options apply only to folders.")
    if args.query is not None or args.author is not None or args.asin is not None:
        raise ConversionError("Metadata search options apply only to folders.")
    load_settings(args, path.parent)
    say(f"Scanning M4B: {path.name}")
    original = read_tags(path)
    audio = scan_m4b(path, original)
    for warning in audio[0].warnings:
        say(warning)
    manual = manual_chapters(
        args, path.parent, path.stem, round(audio[0].duration * SECOND)
    )
    document = metadata_file(path.parent, args.metadata)
    supplied = set()
    metadata = Metadata(**asdict(original))
    if document:
        metadata = load_metadata(document, original, provided=supplied)
        validate_metadata(metadata, changed=supplied, require_title=False)
        say(f"Using {document.name}; metadata lookup skipped.")
    embedded_cover = initialize_cover(args, metadata, audio, path.parent, supplied)
    if not offer_cover(args, metadata, audio, supplied):
        say("Cancelled.")
        return 0
    output = output_path(args, path.parent, metadata) if args.output else path
    say(f"Editing metadata: {path}")
    if args.preview:
        show_metadata(metadata)
        say(f"Output: {output}")
        review_chapters(args, metadata, audio, manual, editing=True)
        return 0
    while True:
        if not args.yes and not edit_metadata(metadata):
            say("Cancelled.")
            return 0
        changed = {
            field.name
            for field in fields(Metadata)
            if getattr(metadata, field.name) != getattr(original, field.name)
        }
        try:
            validate_metadata(metadata, changed=changed, require_title=False)
            if output.exists() and output != path and not args.overwrite:
                raise ConversionError(
                    f"Output already exists: {output}. Use --overwrite to replace it."
                )
            if not output.parent.is_dir():
                raise ConversionError(f"Output folder does not exist: {output.parent}")
            cover = None
            if "cover" in changed:
                if metadata.cover == EMBEDDED_COVER:
                    if embedded_cover is None:
                        raise ConversionError(
                            "This file has no embedded cover to keep."
                        )
                    cover = embedded_cover
                else:
                    cover = read_cover(metadata.cover, path.parent, args.timeout)
        except ConversionError as exc:
            if args.yes:
                raise
            say(f"Cannot save metadata: {exc}")
            continue
        break
    if args.yes:
        show_metadata(metadata)
    plan = review_chapters(args, metadata, audio, manual, editing=True)
    if plan is None:
        say("Cancelled.")
        return 0
    if args.save_metadata:
        args.save_metadata.write_text(
            json.dumps(asdict(metadata), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if not changed and output == path and plan.kind == "keep":
        say("No metadata changes.")
        return 0
    say(f"Saving metadata: {output}")
    update_tags(
        path,
        output,
        metadata,
        cover,
        changed,
        args.overwrite,
        chapter_plan=plan if plan.kind != "keep" else None,
    )
    say(f"Updated: {output}")
    return 0


def run(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    if not folder.exists():
        raise ConversionError(f"Input not found: {folder}")
    if folder.is_file():
        return edit_m4b(args, folder)
    paths = discover_audio(folder)
    load_settings(args, folder)
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise ConversionError(
                f"{tool} is required. Install FFmpeg and ensure it is on PATH."
            )
    say(f"Scanning {len(paths)} audio files.")
    audio, pattern = order_scanned(read_audio(paths), args.order)
    say(f"File order: {pattern}.")
    for track in audio:
        for warning in track.warnings:
            say(f"{track.path.name}: {warning}")
    count = sum(len(t.chapters) for t in audio)
    say(f"Embedded chapters found: {count}.")
    args.channels = args.channels or min(2, max(a.channels for a in audio))
    args.sample_rate = args.sample_rate or min(
        48000, max(22050, max(a.sample_rate for a in audio))
    )
    if args.sample_rate not in {22050, 24000, 32000, 44100, 48000}:
        args.sample_rate = 44100
    local = infer_metadata(folder, audio)
    stem = audio[0].path.stem if len(audio) == 1 else folder.name
    manual = manual_chapters(
        args, folder, stem, round(sum(t.duration for t in audio) * SECOND)
    )
    document = metadata_file(folder, args.metadata)
    supplied = set()
    interactive = not (args.yes or args.preview)
    if document:
        metadata = load_metadata(
            document,
            local,
            authoritative=document.suffix.lower() == ".toml",
            provided=supplied,
        )
        validate_metadata(metadata, changed=supplied, require_title=False)
        say(f"Using {document.name}; metadata lookup skipped.")
    else:
        metadata = local
    embedded_cover = initialize_cover(args, metadata, audio, folder, supplied)
    if document is None and args.provider != "none":
        client = make_client(args)
        identifier = args.asin or (
            local.asin
            if args.provider in {"auto", "libex"}
            and args.query is None
            and args.author is None
            else ""
        )
        if identifier:
            say(f"Fetching metadata for ASIN {identifier}.")
            try:
                metadata = local.overlay(client.book(identifier).metadata)
                metadata.cover = local.cover or metadata.cover
            except ConversionError as exc:
                if args.asin:
                    raise
                say(str(exc))
                metadata = lookup(
                    client,
                    local,
                    audio,
                    args.provider,
                    args.query,
                    args.author,
                    interactive,
                )
        else:
            metadata = lookup(
                client,
                local,
                audio,
                args.provider,
                args.query,
                args.author,
                interactive,
            )
    if args.cover is not None:
        metadata.cover = args.cover
    if not offer_cover(args, metadata, audio, supplied):
        say("Cancelled.")
        return 0
    while True:
        output = output_path(args, folder, metadata)
        preview(metadata, audio, output, args)
        if args.preview:
            review_chapters(args, metadata, audio, manual)
            say("File order:")
            for index, track in enumerate(audio, 1):
                say(f"{index}. {track.path.name}")
            return 0
        if interactive:
            answer = ask(
                "Accept and next [a], edit [e], search [s], or quit [q]:"
            ).lower()
            if answer == "q":
                say("Cancelled.")
                return 0
            if answer == "e":
                if not edit_metadata(metadata):
                    say("Cancelled.")
                    return 0
                output = output_path(args, folder, metadata)
                say(f"Output: {output}")
            elif answer == "s":
                query = ask(f"Search title [{metadata.title}]:") or metadata.title
                author = ask(f"Search author [{metadata.author}]:") or metadata.author
                metadata = lookup(
                    make_client(args), local, audio, "auto", query, author
                )
                continue
            elif answer not in {"a", "accept"}:
                say("Enter a, e, s, or q.")
                continue
        try:
            validate_metadata(metadata, require_title=False)
            if output.exists() and not args.overwrite:
                raise ConversionError(
                    f"Output already exists: {output}. Use --overwrite to replace it."
                )
            if not output.parent.is_dir():
                raise ConversionError(f"Output folder does not exist: {output.parent}")
            if metadata.cover == EMBEDDED_COVER:
                if embedded_cover is None:
                    raise ConversionError("No embedded cover is available.")
                cover = embedded_cover
            else:
                cover = read_cover(metadata.cover, folder, args.timeout)
        except ConversionError as exc:
            if not interactive:
                raise
            say(f"Cannot convert: {exc}")
            say("Edit the metadata, change the output option, or quit.")
            continue
        break
    plan = review_chapters(args, metadata, audio, manual)
    if plan is None:
        say("Cancelled.")
        return 0
    if args.save_metadata:
        args.save_metadata.write_text(
            json.dumps(asdict(metadata), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    convert(
        audio,
        output,
        metadata,
        cover,
        args.bitrate,
        args.sample_rate,
        args.channels,
        args.overwrite,
        say,
        chapter_plan=plan,
    )
    say(f"Created: {output}")
    return 0


def main() -> int:
    args = parser().parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        say("Cancelled.")
        return 130
    except (ConversionError, OSError, MutagenError) as exc:
        print(f"Error: {clean_text(str(exc))}", file=sys.stderr)
        return 1
