import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .chapters import chapter_file, embedded_chapters, file_chapters, resolve_chapters
from .models import AudioFile, Chapter, ChapterChoice, ConversionError, Metadata
from .tags import write_tags


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def encode(
    audio: list[AudioFile],
    target: Path,
    bitrate: str,
    sample_rate: int,
    channels: int,
    progress: Callable[[str], None],
) -> list[Chapter]:
    chapters = []
    total_samples = 0
    with tempfile.TemporaryFile() as encoder_log:
        encoder = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-f",
                "s16le",
                "-ar",
                str(sample_rate),
                "-ac",
                str(channels),
                "-i",
                "pipe:0",
                "-map_metadata",
                "-1",
                "-c:a",
                "aac",
                "-b:a",
                bitrate,
                "-threads",
                "2",
                "-f",
                "mp4",
                str(target),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=encoder_log,
        )
        try:
            for index, track in enumerate(audio, 1):
                progress(f"Converting file {index} of {len(audio)}: {track.path.name}")
                with tempfile.TemporaryFile() as decoder_log:
                    decoder = subprocess.Popen(
                        [
                            "ffmpeg",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-nostdin",
                            "-xerror",
                            "-i",
                            str(track.path),
                            "-map",
                            "0:a:0",
                            "-vn",
                            "-sn",
                            "-dn",
                            "-ar",
                            str(sample_rate),
                            "-ac",
                            str(channels),
                            "-c:a",
                            "pcm_s16le",
                            "-f",
                            "s16le",
                            "pipe:1",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=decoder_log,
                    )
                    count = 0
                    try:
                        while chunk := decoder.stdout.read(256 * 1024):
                            encoder.stdin.write(chunk)
                            count += len(chunk)
                        code = decoder.wait()
                    finally:
                        decoder.stdout.close()
                        stop_process(decoder)
                    if code:
                        decoder_log.seek(0)
                        detail = (
                            decoder_log.read()
                            .decode("utf-8", errors="replace")[-2000:]
                            .strip()
                        )
                        raise ConversionError(
                            f"Could not decode {track.path.name}: {detail}"
                        )
                    if not count or count % (channels * 2):
                        raise ConversionError(
                            f"Invalid decoded audio in {track.path.name}"
                        )
                    samples = count // (channels * 2)
                    chapters.append(
                        Chapter(
                            track.chapter_title, total_samples, total_samples + samples
                        )
                    )
                    total_samples += samples
            encoder.stdin.close()
            if encoder.wait():
                encoder_log.seek(0)
                detail = (
                    encoder_log.read().decode("utf-8", errors="replace")[-2000:].strip()
                )
                raise ConversionError(f"AAC encoding failed: {detail}")
        except BrokenPipeError as exc:
            stop_process(encoder)
            encoder_log.seek(0)
            detail = (
                encoder_log.read().decode("utf-8", errors="replace")[-2000:].strip()
            )
            raise ConversionError(f"AAC encoder stopped: {detail}") from exc
        finally:
            stop_process(encoder)
            try:
                encoder.stdin.close()
            except BrokenPipeError:
                pass
    return chapters


def convert(
    audio: list[AudioFile],
    output: Path,
    metadata: Metadata,
    cover: bytes | None,
    bitrate: str = "96k",
    sample_rate: int = 44100,
    channels: int = 2,
    overwrite: bool = False,
    progress: Callable[[str], None] = print,
    chapter_plan: ChapterChoice | None = None,
) -> None:
    if output.exists() and not overwrite:
        raise ConversionError(
            f"Output already exists: {output}. Use --overwrite to replace it."
        )
    if any(output.resolve() == track.path.resolve() for track in audio):
        raise ConversionError("Output cannot replace a source audio file.")
    if not output.parent.is_dir():
        raise ConversionError(f"Output folder does not exist: {output.parent}")
    with tempfile.TemporaryDirectory(
        prefix=".m4b-work-", dir=output.parent
    ) as directory:
        work = Path(directory)
        encoded = work / "audio.m4b"
        boundaries = encode(audio, encoded, bitrate, sample_rate, channels, progress)
        plan = chapter_plan
        if plan is None:
            embedded = embedded_chapters(audio)
            plan = embedded if embedded and embedded.eligible else file_chapters(audio)
        chapters = resolve_chapters(plan, boundaries, audio, sample_rate)
        metadata_path = work / "chapters.ffmetadata"
        chapter_file(metadata_path, chapters, sample_rate)
        completed = work / "completed.m4b"
        progress("Writing chapters and metadata.")
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(encoded),
                "-f",
                "ffmetadata",
                "-i",
                str(metadata_path),
                "-map",
                "0:a:0",
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(completed),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise ConversionError(f"Could not write chapters: {result.stderr.strip()}")
        write_tags(completed, metadata, cover)
        if overwrite:
            os.replace(completed, output)
        else:
            try:
                os.link(completed, output)
            except FileExistsError as exc:
                raise ConversionError(f"Output already exists: {output}") from exc
