import os
import shutil
import tempfile
from dataclasses import fields
from pathlib import Path
from urllib.parse import urlsplit

import requests
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from .chapters import remux_chapters
from .models import ChapterChoice, ConversionError, Metadata

MAX_COVER_BYTES = 20 * 1024 * 1024
EMBEDDED_COVER = "Embedded cover"
STANDARD_TAGS = {
    "title": ("\xa9nam", "\xa9alb"),
    "author": ("\xa9ART", "aART"),
    "narrator": ("\xa9wrt",),
    "genre": ("\xa9gen",),
    "publication_date": ("\xa9day",),
    "description": ("ldes", "desc"),
    "copyright": ("cprt",),
    "series": ("\xa9grp",),
    "sort_title": ("sonm",),
    "sort_album": ("soal",),
    "sort_author": ("soar",),
}
FREEFORM_TAGS = {
    "subtitle": "SUBTITLE",
    "narrator": "NARRATOR",
    "series": "SERIES",
    "book_number": "SERIES-PART",
    "publisher": "PUBLISHER",
    "language": "LANGUAGE",
    "isbn": "ISBN",
    "asin": "ASIN",
    "abridged": "ABRIDGED",
    "original_publication_date": "ORIGINALDATE",
    "source": "METADATA_SOURCE",
}


def freeform_name(key: str) -> str:
    prefix = "----:com.apple.itunes:"
    return (
        key[len(prefix) :].casefold().replace("_", "-")
        if key.casefold().startswith(prefix)
        else ""
    )


def tag_text(values) -> str:
    if not isinstance(values, (list, tuple)):
        values = [values]
    return "; ".join(
        value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
        for value in values
        if isinstance(value, (str, bytes))
    )


def read_tags(path: Path) -> Metadata:
    book = MP4(path)
    tags = book.tags or {}
    metadata = Metadata(genre="", abridged="", source="Existing M4B")
    for field in fields(Metadata):
        name = field.name
        freeform = FREEFORM_TAGS.get(name, "").casefold().replace("_", "-")
        aliases = {freeform, "audible-asin"} if name == "asin" else {freeform}
        candidates = [key for key in tags if freeform and freeform_name(key) in aliases]
        candidates.extend(STANDARD_TAGS.get(name, ()))
        for key in candidates:
            value = tag_text(tags.get(key, []))
            if value:
                setattr(metadata, name, value)
                break
    metadata.cover = EMBEDDED_COVER if tags.get("covr") else ""
    return metadata


def read_cover(value: str, folder: Path, timeout: float) -> bytes | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ConversionError(f"Invalid cover path or URL: {value}") from exc
    if parsed.scheme in {"http", "https"}:
        try:
            with requests.get(
                value,
                timeout=timeout,
                stream=True,
                headers={"User-Agent": "m4b-converter/0.1"},
            ) as response:
                response.raise_for_status()
                chunks = []
                length = 0
                for chunk in response.iter_content(65536):
                    length += len(chunk)
                    if length > MAX_COVER_BYTES:
                        raise ConversionError("Cover exceeds 20 MB.")
                    chunks.append(chunk)
                data = b"".join(chunks)
        except requests.RequestException as exc:
            raise ConversionError(f"Could not download cover: {exc}") from exc
    else:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = folder / path
        try:
            with path.open("rb") as handle:
                data = handle.read(MAX_COVER_BYTES + 1)
        except OSError as exc:
            raise ConversionError(f"Could not read cover {path}: {exc}") from exc
        if len(data) > MAX_COVER_BYTES:
            raise ConversionError("Cover exceeds 20 MB.")
    cover_format(data)
    return data


def cover_format(data: bytes) -> int:
    if data.startswith(b"\xff\xd8\xff"):
        return MP4Cover.FORMAT_JPEG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return MP4Cover.FORMAT_PNG
    raise ConversionError("Cover must be a JPEG or PNG image.")


def write_tags(
    path: Path,
    metadata: Metadata,
    cover: bytes | None,
    changed: set[str] | None = None,
) -> None:
    book = MP4(path)
    if book.tags is None:
        book.add_tags()
    tags = book.tags
    for field, atoms in STANDARD_TAGS.items():
        if changed is not None and field not in changed:
            continue
        value = getattr(metadata, field)
        for atom in atoms:
            if value:
                tags[atom] = [value]
            else:
                tags.pop(atom, None)
    if changed is None:
        tags["stik"] = [2]
        tags["pgap"] = True
    for field, name in FREEFORM_TAGS.items():
        if changed is not None and field not in changed:
            continue
        normalized = name.casefold().replace("_", "-")
        for key in list(tags):
            aliases = {normalized, "audible-asin"} if field == "asin" else {normalized}
            if freeform_name(key) in aliases:
                del tags[key]
        value = getattr(metadata, field)
        if value:
            tags[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(value.encode("utf-8"))]
    if changed is None or "cover" in changed:
        if cover is not None:
            tags["covr"] = [MP4Cover(cover, imageformat=cover_format(cover))]
        else:
            tags.pop("covr", None)
    book.save()


def update_tags(
    source: Path,
    output: Path,
    metadata: Metadata,
    cover: bytes | None,
    changed: set[str],
    overwrite: bool = False,
    chapter_plan: ChapterChoice | None = None,
) -> None:
    same_file = source.resolve() == output.resolve()
    if output.exists() and not same_file and not overwrite:
        raise ConversionError(
            f"Output already exists: {output}. Use --overwrite to replace it."
        )
    if not output.parent.is_dir():
        raise ConversionError(f"Output folder does not exist: {output.parent}")
    with tempfile.TemporaryDirectory(
        prefix=".m4b-work-", dir=output.parent
    ) as directory:
        temporary = Path(directory) / "updated.m4b"
        if chapter_plan is not None and chapter_plan.kind != "keep":
            original_tags = MP4(source).tags
            remux_chapters(source, temporary, chapter_plan)
            updated = MP4(temporary)
            if updated.tags is None:
                updated.add_tags()
            updated.tags.clear()
            if original_tags:
                updated.tags.update(original_tags)
            updated.save()
            shutil.copystat(source, temporary)
            os.utime(temporary, None)
        else:
            shutil.copy2(source, temporary)
        if changed:
            write_tags(temporary, metadata, cover, changed)
        if same_file or overwrite:
            os.replace(temporary, output)
        else:
            try:
                os.link(temporary, output)
            except FileExistsError as exc:
                raise ConversionError(f"Output already exists: {output}") from exc
