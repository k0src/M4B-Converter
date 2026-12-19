import json
import math
import re
import shutil
import struct
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .models import AudioFile, Chapter, ChapterChoice, ChapterMark, ConversionError

SECOND = 1_000_000


def timestamp(value: str) -> int:
    parts = value.split(":")
    if len(parts) not in {2, 3} or not re.fullmatch(
        r"\d+(?::\d{1,2}){1,2}(?:\.\d{1,6})?", value
    ):
        raise ConversionError(f"Invalid chapter timestamp: {value}")
    try:
        numbers = [Decimal(p) for p in parts]
        if numbers[-1] >= 60 or (len(parts) == 3 and numbers[-2] >= 60):
            raise ValueError
        return int(sum(n * 60**i for i, n in enumerate(reversed(numbers))) * SECOND)
    except (ValueError, InvalidOperation) as exc:
        raise ConversionError(f"Invalid chapter timestamp: {value}") from exc


def time_text(microseconds: int) -> str:
    milliseconds = max(0, microseconds // 1000)
    seconds, ms = divmod(milliseconds, 1000)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}.{ms:03d}"


def validate_chapters(
    marks: list[ChapterMark], duration_us: int, *, first_zero: bool = True
) -> None:
    if not marks:
        raise ConversionError("The chapter list is empty.")
    if first_zero and marks[0].start_us != 0:
        raise ConversionError("The first chapter must start at 00:00:00.000.")
    previous = -1
    for index, mark in enumerate(marks, 1):
        if not mark.title.strip():
            raise ConversionError(f"Chapter {index} has no title.")
        if mark.start_us <= previous or mark.start_us < 0:
            raise ConversionError(
                f"Chapter {index} timestamps must be unique and increasing."
            )
        if mark.start_us >= duration_us:
            raise ConversionError(
                f"Chapter {index} starts beyond the end of the audio."
            )
        if mark.end_us <= mark.start_us:
            raise ConversionError(f"Chapter {index} has an invalid end time.")
        previous = mark.start_us


def find_chapter_file(folder: Path, explicit: Path | None, stem: str) -> Path | None:
    if explicit is not None:
        return explicit.expanduser().resolve()
    paths = list(
        dict.fromkeys(
            p
            for p in [folder / "chapters.txt", folder / f"{stem}.chapters.txt"]
            if p.is_file()
        )
    )
    if len(paths) > 1:
        raise ConversionError(
            "Multiple chapter files found. Select one with --chapters."
        )
    return paths[0] if paths else None


def load_chapters(path: Path, duration_us: int) -> ChapterChoice:
    if path.suffix.lower() != ".txt":
        raise ConversionError("Chapter files must be timestamp/title .txt files.")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ConversionError(f"Could not read chapter file {path}: {exc}") from exc
    marks = []
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            stamp, title = line.strip().split(maxsplit=1)
            start = timestamp(stamp)
            if marks and start <= marks[-1].start_us:
                raise ConversionError("Chapter starts must be unique and increasing.")
            marks.append(ChapterMark(title.strip(), start, duration_us))
        except (ValueError, ConversionError) as exc:
            raise ConversionError(
                f"Invalid chapter file {path}, line {number}: {exc}"
            ) from exc
    for mark, following in zip(marks, marks[1:], strict=False):
        mark.end_us = following.start_us
    try:
        validate_chapters(marks, duration_us)
    except ConversionError as exc:
        raise ConversionError(f"Invalid chapter file {path}: {exc}") from exc
    return ChapterChoice(path.name, "manual", marks, runtime_us=duration_us)


def file_chapters(audio: list[AudioFile]) -> ChapterChoice:
    offset = 0
    marks, per_file = [], []
    for track in audio:
        duration = round(track.duration * SECOND)
        local = ChapterMark(track.chapter_title, 0, duration)
        per_file.append([local])
        marks.append(ChapterMark(local.title, offset, offset + duration))
        offset += duration
    return ChapterChoice("File boundaries", "files", marks, per_file, offset)


def embedded_chapters(audio: list[AudioFile]) -> ChapterChoice | None:
    if not any(t.chapters for t in audio):
        return None
    marks, per_file, warnings = [], [], []
    offset, missing = 0, 0
    for track in audio:
        duration = round(track.duration * SECOND)
        local = track.chapters
        if not local:
            missing += 1
            local = [ChapterMark(track.chapter_title, 0, duration)]
        per_file.append(local)
        marks.extend(
            ChapterMark(m.title, offset + m.start_us, offset + m.end_us) for m in local
        )
        offset += duration
        warnings.extend(track.warnings)
    if missing:
        warnings.append(
            f"{missing} files have no usable embedded chapters, using file boundaries."
        )
    return ChapterChoice(
        "Embedded chapters",
        "embedded",
        marks,
        per_file,
        offset,
        warnings,
        eligible=not missing,
    )


def assess_api(
    choice: ChapterChoice, audio: list[AudioFile], reference: ChapterChoice | None
) -> None:
    duration = round(sum(t.duration for t in audio) * SECOND)
    try:
        validate_chapters(choice.chapters, duration)
    except ConversionError as exc:
        choice.eligible = False
        choice.warnings.append(str(exc))
    delta = abs(choice.runtime_us - duration)
    if delta > max(SECOND, len(audio) * 50_000):
        choice.eligible = False
        choice.warnings.append(
            f"Runtime differs from local audio by {delta / SECOND:.3f} seconds."
        )
    identifiers = {t.tags.get("asin", "").upper() for t in audio if t.tags.get("asin")}
    if identifiers and identifiers != {choice.asin.upper()}:
        choice.eligible = False
        choice.warnings.append(
            "The API ASIN differs from the embedded recording identifier."
        )
    if reference is not None:
        if len(reference.chapters) != len(choice.chapters):
            choice.eligible = False
            choice.warnings.append(
                f"Different chapter count: local {len(reference.chapters)}, "
                f"API {len(choice.chapters)}."
            )
        elif reference.chapters:
            maximum = max(
                abs(a.start_us - b.start_us)
                for a, b in zip(reference.chapters, choice.chapters, strict=True)
            )
            if maximum > max(250_000, len(audio) * 50_000):
                choice.eligible = False
                choice.warnings.append(
                    f"Different chapter start times, up to {maximum / SECOND:.3f} seconds."
                )


def resolve_chapters(
    choice: ChapterChoice,
    boundaries: list[Chapter],
    audio: list[AudioFile],
    rate: int,
) -> list[Chapter]:
    if choice.kind == "none":
        return []
    total = boundaries[-1].end
    if choice.per_file is not None:
        marks = [
            Chapter(
                mark.title,
                boundary.start + (mark.start_us * rate + SECOND // 2) // SECOND,
                0,
            )
            for boundary, local in zip(boundaries, choice.per_file, strict=True)
            for mark in local
        ]
    else:
        marks = [
            Chapter(m.title, (m.start_us * rate + SECOND // 2) // SECOND, 0)
            for m in choice.chapters
        ]
    if not marks or marks[0].start != 0:
        raise ConversionError("The final chapter list must begin at zero.")
    for index, mark in enumerate(marks):
        if (
            mark.start < 0
            or mark.start >= total
            or (index and mark.start <= marks[index - 1].start)
        ):
            raise ConversionError("Chapter timestamps do not fit the decoded audio.")
        mark.end = marks[index + 1].start if index + 1 < len(marks) else total
    return marks


def escape_metadata(value: str) -> str:
    for char in ("\\", "=", ";", "#", "\n"):
        value = value.replace(char, "\\" + char)
    return value.replace("\r", "")


def chapter_file(path: Path, chapters: list[Chapter], sample_rate: int) -> None:
    lines = [";FFMETADATA1"]
    for chapter in chapters:
        lines.extend(
            [
                "[CHAPTER]",
                f"TIMEBASE=1/{sample_rate}",
                f"START={chapter.start}",
                f"END={chapter.end}",
                f"title={escape_metadata(chapter.title)}",
            ]
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def chapter_track_ids(path: Path) -> set[int]:
    references = set()
    with path.open("rb") as stream:

        def walk(start, end, level):
            position = start
            while position + 8 <= end:
                stream.seek(position)
                size, kind = struct.unpack(">I4s", stream.read(8))
                header = 8
                if size == 1:
                    raw = stream.read(8)
                    if len(raw) != 8:
                        raise ConversionError("Invalid MP4 atom size.")
                    size, header = struct.unpack(">Q", raw)[0], 16
                elif size == 0:
                    size = end - position
                if size < header or position + size > end:
                    raise ConversionError("Invalid MP4 atom bounds.")
                if kind == b"chap" and level == b"tref":
                    payload = stream.read(size - header)
                    if len(payload) % 4:
                        raise ConversionError("Invalid MP4 chapter reference.")
                    references.update(v[0] for v in struct.iter_unpack(">I", payload))
                elif kind in {b"moov", b"trak", b"tref"}:
                    walk(position + header, position + size, kind)
                position += size

        stream.seek(0, 2)
        walk(0, stream.tell(), b"")
    return references


def remux_chapters(source: Path, output: Path, choice: ChapterChoice) -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise ConversionError(f"{tool} is required to change M4B chapters.")
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(source),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise ConversionError(
                f"Cannot inspect M4B chapters: {result.stderr.strip()}"
            )
        data = json.loads(result.stdout)
        duration = float(data["format"]["duration"])
    except (ValueError, TypeError, KeyError) as exc:
        raise ConversionError("Cannot determine M4B audio duration.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise ConversionError("Cannot determine M4B duration.")
    duration_us = round(duration * SECOND)
    marks = choice.chapters
    if marks:
        validate_chapters(marks, duration_us)
    references = chapter_track_ids(source)
    excluded = []
    for stream in data["streams"]:
        try:
            identifier = int(stream.get("id", ""), 0)
        except (ValueError, TypeError):
            continue
        if identifier in references:
            excluded.extend(["-map", f"-0:{stream['index']}"])
    metadata_path = output.with_suffix(".ffmetadata")
    normalized = [
        Chapter(
            m.title,
            m.start_us,
            marks[i + 1].start_us if i + 1 < len(marks) else duration_us,
        )
        for i, m in enumerate(marks)
    ]
    chapter_file(metadata_path, normalized, SECOND)
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(source),
        "-f",
        "ffmetadata",
        "-i",
        str(metadata_path),
        "-map",
        "0",
        *excluded,
        "-map_metadata",
        "1",
        "-map_chapters",
        "1",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise ConversionError(f"Could not update chapters: {result.stderr.strip()}")
