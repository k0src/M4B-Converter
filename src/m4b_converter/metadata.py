import re
from difflib import SequenceMatcher
from html.parser import HTMLParser
from typing import Any

import requests

from .models import Candidate, ChapterChoice, ChapterMark, ConversionError, Metadata


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def clean_text(value: Any) -> str:
    parser = TextParser()
    parser.feed(str(value or ""))
    text = "".join(parser.parts)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def names(items: Any) -> str:
    if isinstance(items, str):
        return clean_text(items)
    return "; ".join(
        dict.fromkeys(
            (
                clean_text(item.get("name", ""))
                if isinstance(item, dict)
                else clean_text(item)
            )
            for item in (items or [])
            if item
        )
    )


def from_libex(book: dict) -> Candidate:
    series = (book.get("series") or [{}])[0]
    book_format = str(book.get("bookFormat") or "").lower()
    return Candidate(
        Metadata(
            title=clean_text(book.get("title")),
            subtitle=clean_text(book.get("subtitle")),
            author=names(book.get("authors")),
            narrator=names(book.get("narrators")),
            series=clean_text(series.get("name")),
            book_number=clean_text(series.get("position")),
            description=clean_text(book.get("summary") or book.get("description")),
            publisher=clean_text(book.get("publisher")),
            publication_date=clean_text(book.get("releaseDate"))[:10],
            language=clean_text(book.get("language")),
            genre=names(book.get("genres")),
            copyright=clean_text(book.get("copyright")),
            isbn=clean_text(book.get("isbn")),
            asin=clean_text(book.get("asin")),
            abridged={"unabridged": "no", "abridged": "yes"}.get(
                book_format, "unknown"
            ),
            cover=clean_text(book.get("imageUrl")),
            source="Libex",
        ),
        float(book.get("lengthMinutes") or 0),
    )


def from_audiosilo(book: dict) -> Candidate:
    series = (book.get("series") or [{}])[0]
    return Candidate(
        Metadata(
            title=clean_text(book.get("title")),
            subtitle=clean_text(book.get("subtitle")),
            author=clean_text(book.get("author")),
            narrator=clean_text(book.get("narrator")),
            series=clean_text(series.get("series")),
            book_number=clean_text(series.get("sequence")),
            description=clean_text(book.get("description")),
            publisher=clean_text(book.get("publisher")),
            publication_date=clean_text(book.get("publishedYear")),
            language=clean_text(book.get("language")),
            genre=names(book.get("genres")),
            isbn=clean_text(book.get("isbn")),
            asin=clean_text(book.get("asin")),
            cover=clean_text(book.get("cover")),
            source="AudioSilo",
        ),
        float(book.get("duration") or 0),
    )


class MetadataClient:
    def __init__(self, libex_url: str, audiosilo_url: str, region: str, timeout: float):
        self.libex_url = libex_url.rstrip("/")
        self.audiosilo_url = audiosilo_url.rstrip("/")
        self.region = region
        self.timeout = timeout
        self.last_source = ""
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "m4b-converter/0.1"

    def get(self, url: str, params: dict | None = None) -> Any:
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
            response.raise_for_status()
            self.last_source = response.headers.get("X-Libex-Source", "")
            if len(response.content) > 10 * 1024 * 1024:
                raise ConversionError("Metadata response exceeds 10 MB.")
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            raise ConversionError(f"Metadata request failed: {exc}") from exc

    def book(self, asin: str) -> Candidate:
        if not re.fullmatch(r"[A-Za-z0-9]{10}", asin):
            raise ConversionError("ASIN must contain exactly 10 letters or digits.")
        data = self.get(
            f"{self.libex_url}/book/{asin.upper()}", {"region": self.region}
        )
        if not isinstance(data, dict) or not data.get("title"):
            raise ConversionError("Libex returned an invalid book response.")
        try:
            return from_libex(data)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ConversionError("Libex returned an invalid book response.") from exc

    def search_libex(self, title: str, author: str) -> list[Candidate]:
        params = {"title": title, "limit": 10, "region": self.region}
        if author:
            params["author"] = author
        data = self.get(f"{self.libex_url}/search", params)
        if not data and author:
            params.pop("author")
            data = self.get(f"{self.libex_url}/search", params)
        if not isinstance(data, list):
            raise ConversionError("Libex returned an invalid search response.")
        return [
            from_libex(book)
            for book in data
            if isinstance(book, dict) and book.get("title")
        ]

    def search_audiosilo(self, title: str, author: str) -> list[Candidate]:
        data = self.get(
            f"{self.audiosilo_url}/abs/search", {"query": title, "author": author}
        )
        if not isinstance(data, dict) or not isinstance(data.get("matches"), list):
            raise ConversionError("AudioSilo returned an invalid search response.")
        return [
            from_audiosilo(b)
            for b in data["matches"]
            if isinstance(b, dict) and b.get("title")
        ]

    def search(
        self, title: str, author: str, provider: str
    ) -> tuple[list[Candidate], list[str]]:
        errors = []
        for name in ["libex", "audiosilo"] if provider == "auto" else [provider]:
            try:
                candidates = getattr(self, f"search_{name}")(title, author)
                if candidates:
                    return candidates, errors
            except (
                ConversionError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ) as exc:
                errors.append(f"{name}: {exc}")
        return [], errors

    def chapters(
        self, metadata: Metadata, provider: str
    ) -> tuple[ChapterChoice | None, list[str]]:
        if not metadata.asin and not metadata.isbn:
            return None, ["No recording identifier; chapter lookup skipped."]
        if metadata.asin and not re.fullmatch(r"[A-Za-z0-9]{10}", metadata.asin):
            return None, ["Invalid ASIN; chapter lookup skipped."]
        errors = []
        providers = (
            ["libex", "audiosilo", "audnexus"] if provider == "auto" else [provider]
        )
        for name in providers:
            try:
                if name == "audiosilo":
                    params = (
                        {"asin": metadata.asin}
                        if metadata.asin
                        else {"isbn": metadata.isbn}
                    )
                    match = self.get(f"{self.audiosilo_url}/api/v1/lookup", params)
                    work, recording = match["work"]["id"], match["recording_id"]
                    data = self.get(
                        f"{self.audiosilo_url}/api/v1/works/{work}/recordings/{recording}/chapters"
                    )
                    marks = [
                        ChapterMark(
                            str(c["title"]),
                            int(c["start_ms"]) * 1000,
                            (int(c["start_ms"]) + int(c["length_ms"])) * 1000,
                        )
                        for c in data["chapters"]
                    ]
                    source = f"AudioSilo ({work}/{recording})"
                    runtime = max((m.end_us for m in marks), default=0)
                    accurate = True
                else:
                    if not metadata.asin:
                        continue
                    if name == "audnexus":
                        url = f"https://api.audnex.us/books/{metadata.asin.upper()}/chapters"
                    else:
                        url = f"{self.libex_url}/book/{metadata.asin.upper()}/chapters"
                    data = self.get(url, {"region": self.region})
                    marks = []

                    def visit(chapters, prefix="", target=marks):
                        for c in chapters:
                            title = str(c.get("title") or f"Chapter {len(target) + 1}")
                            start = int(c["startOffsetMs"]) * 1000
                            children = c.get("chapters") or []
                            if children:
                                if start < int(children[0]["startOffsetMs"]) * 1000:
                                    target.append(
                                        ChapterMark(
                                            title,
                                            start,
                                            int(children[0]["startOffsetMs"]) * 1000,
                                        )
                                    )
                                visit(children, title, target)
                            else:
                                target.append(
                                    ChapterMark(
                                        f"{prefix}: {title}" if prefix else title,
                                        start,
                                        start + int(c["lengthMs"]) * 1000,
                                    )
                                )

                    visit(data["chapters"])
                    source = "Audible via " + (
                        "Audnexus" if name == "audnexus" else "Libex"
                    )
                    if self.last_source and name == "libex":
                        source += f" (served from {self.last_source})"
                    runtime = int(data["runtimeLengthMs"]) * 1000
                    accurate = bool(data.get("isAccurate", False))
                if not marks:
                    continue
                source += f"; ASIN {metadata.asin or '(none)'}; {self.region}"
                if metadata.narrator:
                    source += f"; narrator {metadata.narrator}"
                warnings = (
                    []
                    if accurate
                    else ["The provider marks these chapter times as estimated."]
                )
                return (
                    ChapterChoice(
                        source,
                        "api",
                        marks,
                        runtime_us=runtime,
                        warnings=warnings,
                        eligible=accurate,
                        asin=metadata.asin,
                    ),
                    errors,
                )
            except (
                ConversionError,
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
            ) as exc:
                errors.append(f"Chapter lookup failed ({name}): {exc}")
        return None, errors


def rank_candidates(
    candidates: list[Candidate],
    title: str,
    author: str,
    duration: float,
) -> list[Candidate]:
    def tokens(value: str) -> set[str]:
        return set(re.findall(r"\w+", value.casefold()))

    title_words, author_words = tokens(title), tokens(author)

    def score(candidate: Candidate) -> float:
        book = candidate.metadata
        overlap = len(title_words & tokens(book.title)) / max(1, len(title_words))
        author_overlap = len(author_words & tokens(book.author)) / max(
            1, len(author_words)
        )
        similarity = SequenceMatcher(
            None, title.casefold(), book.title.casefold()
        ).ratio()
        runtime = 0
        if candidate.minutes and duration:
            runtime = max(0, 1 - abs(candidate.minutes * 60 - duration) / duration)
        return overlap * 4 + author_overlap * 3 + similarity + runtime

    return sorted(candidates, key=score, reverse=True)
