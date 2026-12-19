from dataclasses import dataclass, field, fields
from pathlib import Path


class ConversionError(Exception):
    pass


@dataclass
class Metadata:
    title: str = ""
    subtitle: str = ""
    author: str = ""
    narrator: str = ""
    series: str = ""
    book_number: str = ""
    description: str = ""
    publisher: str = ""
    publication_date: str = ""
    original_publication_date: str = ""
    language: str = ""
    genre: str = "Audiobook"
    copyright: str = ""
    isbn: str = ""
    asin: str = ""
    abridged: str = "unknown"
    cover: str = ""
    source: str = "Local files"
    sort_title: str = ""
    sort_album: str = ""
    sort_author: str = ""

    @classmethod
    def empty(cls, source: str = "Local files") -> "Metadata":
        return cls(genre="", abridged="", source=source)

    def overlay(self, other: "Metadata") -> "Metadata":
        values = {f.name: getattr(self, f.name) for f in fields(self)}
        for item in fields(other):
            value = getattr(other, item.name)
            if value and not (item.name == "abridged" and value == "unknown"):
                values[item.name] = value
        return Metadata(**values)


METADATA_FIELDS = (
    ("title", "Title"),
    ("subtitle", "Subtitle"),
    ("author", "Author"),
    ("narrator", "Narrator"),
    ("series", "Series"),
    ("book_number", "Book number"),
    ("description", "Description"),
    ("publisher", "Publisher"),
    ("publication_date", "Publication date"),
    ("original_publication_date", "Original publication date"),
    ("language", "Language"),
    ("genre", "Genre"),
    ("copyright", "Copyright"),
    ("isbn", "ISBN"),
    ("asin", "ASIN"),
    ("abridged", "Abridged"),
    ("sort_title", "Sort title"),
    ("sort_album", "Sort album"),
    ("sort_author", "Sort author"),
    ("cover", "Cover"),
)


@dataclass
class AudioFile:
    path: Path
    duration: float
    sample_rate: int
    channels: int
    tags: dict[str, str]
    chapter_title: str
    chapters: list["ChapterMark"] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    chapter_scan_known: bool = True


@dataclass
class Candidate:
    metadata: Metadata
    minutes: float = 0


@dataclass
class Chapter:
    title: str
    start: int
    end: int


@dataclass
class ChapterMark:
    title: str
    start_us: int
    end_us: int


@dataclass
class ChapterChoice:
    source: str
    kind: str
    chapters: list[ChapterMark] = field(default_factory=list)
    per_file: list[list[ChapterMark]] | None = None
    runtime_us: int = 0
    warnings: list[str] = field(default_factory=list)
    eligible: bool = True
    asin: str = ""
    known: bool = True
