"""Find archives with long filenames and rename them using the title in galleryinfo.txt."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ehclone.config import config
from ehclone.core.validator import ARCHIVE_SUFFIXES, normalize_filename
from ehclone.logger import logger


GALLERYINFO_NAME = 'galleryinfo.txt'
GID_FROM_NAME_RE = re.compile(r' \[(\d+)\]$')
GID_FROM_URL_RE = re.compile(r'/g/(\d+)/[0-9a-f]+/')
DEFAULT_MIN_FILENAME_BYTES = 231


@dataclass
class RenameSummary:
    scanned: int = 0
    candidates: int = 0
    affected: int = 0
    renamed: int = 0
    missing_info: int = 0
    errors: int = 0


def iter_archives(targets: Iterable[Path]) -> Iterator[Path]:
    """Yield archive files under the given files or directories."""
    seen: set[Path] = set()
    for target in targets:
        if target.is_file():
            resolved = target.resolve()
            if resolved.suffix.lower() in ARCHIVE_SUFFIXES and resolved not in seen:
                seen.add(resolved)
                yield resolved
        elif target.is_dir():
            for path in sorted(target.rglob('*')):
                if path.is_file() and path.suffix.lower() in ARCHIVE_SUFFIXES:
                    resolved = path.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        yield resolved
        else:
            logger.warning('Target path does not exist: {}', target)


def read_galleryinfo(archive: Path) -> str | None:
    """Extract only galleryinfo.txt from an archive into memory via 7z."""
    result = subprocess.run(
        ['7z', 'x', '-so', '-bd', str(archive.resolve()), GALLERYINFO_NAME],
        capture_output=True,
        check=True,
    )
    if not result.stdout:
        return None
    return result.stdout.decode('utf-8')


def extract_title(info_text: str) -> str | None:
    """Read the full title from the galleryinfo.txt header."""
    for line in info_text.splitlines():
        if (
            not line.strip()
            or line.startswith("Uploader's Comments:")
            or line.startswith('Downloaded by E-Hentai archiver from')
        ):
            break
        if line.startswith('Title:'):
            title = line.partition(':')[2].strip()
            return title or None
    return None


def build_renamed_path(archive: Path, title: str, info_text: str) -> Path:
    """Compute the destination path using the 230-byte normalized title rule."""
    normalized = normalize_filename(title)
    gid_match = GID_FROM_NAME_RE.search(archive.stem) or GID_FROM_URL_RE.search(info_text)
    if gid_match:
        return archive.with_name(f'{normalized} [{gid_match.group(1)}]{archive.suffix}')
    return archive.with_name(f'{normalized}{archive.suffix}')


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_archive(archive: Path, destination: Path) -> None:
    """Atomically rename an archive without overwriting an existing file."""
    archive = archive.resolve()
    destination = destination.resolve()
    if destination == archive:
        return
    if destination.exists():
        raise FileExistsError(f'Target archive already exists: {destination}')
    archive.replace(destination)
    _sync_directory(destination.parent)
    if destination.parent != archive.parent:
        _sync_directory(archive.parent)


def check_and_fix_long_filenames(
    targets: Iterable[Path],
    *,
    fix: bool = False,
    min_bytes: int = DEFAULT_MIN_FILENAME_BYTES,
) -> RenameSummary:
    """Scan targets for long archive filenames and rename them from galleryinfo.txt."""
    summary = RenameSummary()

    for archive in iter_archives(targets):
        summary.scanned += 1
        if len(archive.name.encode('utf-8')) < min_bytes:
            continue

        summary.candidates += 1
        try:
            info_text = read_galleryinfo(archive)
        except Exception as exc:
            summary.errors += 1
            logger.error('Failed to read {} from {}: {}', GALLERYINFO_NAME, archive, exc)
            continue

        if info_text is None:
            summary.missing_info += 1
            logger.warning('Missing {} in {}', GALLERYINFO_NAME, archive)
            continue

        title = extract_title(info_text)
        if not title:
            summary.missing_info += 1
            logger.warning('Missing Title in {} of {}', GALLERYINFO_NAME, archive)
            continue

        destination = build_renamed_path(archive, title, info_text)
        if destination == archive:
            continue

        summary.affected += 1
        if not fix:
            logger.info('Would rename {} -> {}', archive.name, destination.name)
            continue

        try:
            rename_archive(archive, destination)
        except Exception as exc:
            summary.errors += 1
            logger.error('Failed to rename {} -> {}: {}', archive, destination, exc)
            continue

        summary.renamed += 1
        logger.info('Renamed {} -> {}', archive.name, destination.name)

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Find archives with long filenames and rename them using galleryinfo.txt.',
    )
    parser.add_argument(
        'paths',
        nargs='*',
        type=Path,
        help='Archive files or directories to scan (default: config.dest).',
    )
    parser.add_argument(
        '--fix',
        action='store_true',
        help='Apply renames (default is dry run).',
    )
    parser.add_argument(
        '--min-bytes',
        type=int,
        default=DEFAULT_MIN_FILENAME_BYTES,
        help=(
            'Minimum UTF-8 filename byte length to inspect '
            f'(default: {DEFAULT_MIN_FILENAME_BYTES}).'
        ),
    )
    args = parser.parse_args(argv)
    if args.min_bytes < 1:
        parser.error('--min-bytes must be at least 1')

    targets = args.paths or [config.dest]
    mode = 'FIX' if args.fix else 'CHECK (dry-run)'
    logger.info(
        'Starting long filename scan in {} mode (min_bytes={}) for {}',
        mode,
        args.min_bytes,
        [str(p) for p in targets],
    )

    summary = check_and_fix_long_filenames(
        targets,
        fix=args.fix,
        min_bytes=args.min_bytes,
    )
    logger.info(
        'Done ({}): scanned={}, candidates={}, affected={}, renamed={}, missing_info={}, errors={}',
        mode,
        summary.scanned,
        summary.candidates,
        summary.affected,
        summary.renamed,
        summary.missing_info,
        summary.errors,
    )
    if not args.fix and summary.affected:
        logger.info('Re-run with --fix to rename affected archives.')
    logger.complete()
    return 1 if summary.errors else 0


if __name__ == '__main__':
    sys.exit(main())
