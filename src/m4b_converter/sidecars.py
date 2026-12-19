import json
import tomllib
from dataclasses import asdict, fields
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .models import ConversionError, Metadata


def metadata_file(folder: Path, explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit.expanduser().resolve()
    path = folder / "metadata.toml"
    return path if path.is_file() else None


def load_metadata(
    path: Path,
    base: Metadata,
    *,
    authoritative: bool = False,
    provided: set[str] | None = None,
) -> Metadata:
    path = path.expanduser().resolve()
    is_toml = path.suffix.lower() == ".toml"
    if path.suffix.lower() not in {".json", ".toml"}:
        raise ConversionError("Metadata files must use .toml or .json.")
    try:
        if is_toml:
            with path.open("rb") as stream:
                data = tomllib.load(stream)
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConversionError(f"Could not read metadata {path}: {exc}") from exc
    allowed = {f.name for f in fields(Metadata)}
    if not isinstance(data, dict):
        raise ConversionError(f"Metadata in {path} must contain key/value pairs.")
    unknown = set(data) - allowed
    if unknown:
        raise ConversionError(
            f"Unknown metadata keys in {path}: {', '.join(sorted(unknown))}"
        )
    if provided is not None:
        provided.update(data)
    for key, value in data.items():
        if is_toml and key == "abridged" and isinstance(value, bool):
            data[key] = "yes" if value else "no"
        elif (
            is_toml
            and key in {"publication_date", "original_publication_date"}
            and isinstance(
                value,
                (date, datetime),
            )
        ):
            data[key] = value.isoformat()
        elif not isinstance(value, str):
            raise ConversionError(
                f"Metadata field {key} in {path} must be a string"
                + (
                    " (abridged may also be a boolean)."
                    if is_toml
                    else ". Values must be strings."
                )
            )
    if is_toml and data.get("cover"):
        try:
            if not urlsplit(data["cover"]).scheme:
                data["cover"] = str(
                    (path.parent / Path(data["cover"]).expanduser()).resolve()
                )
        except ValueError as exc:
            raise ConversionError(f"Invalid cover path or URL in {path}") from exc
    initial = Metadata.empty(str(path.name)) if authoritative else base
    values = {**asdict(initial), **data}
    if is_toml and "source" not in data:
        values["source"] = path.name
    return Metadata(**values)
