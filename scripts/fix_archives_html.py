"""Check and fix HTML-escaped galleryinfo.txt metadata in existing archives."""

from __future__ import annotations

import argparse
import html
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from html.entities import html5
from pathlib import Path

from ehclone.config import config
from ehclone.core.validator import ARCHIVE_SUFFIXES, _reject_symlinks, normalize_filename, safe_move
from ehclone.logger import logger


# Require a trailing semicolon so already-unescaped text containing bare HTML5
# legacy entity prefixes (e.g. "A&copy", "foo&notbar", "?a=1&reg=2") is untouched.
# Filenames passed through normalize_filename() also had "&" converted to "＆".
HTML_ENTITY_RE = re.compile(r'&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);')
FILENAME_ENTITY_RE = re.compile(r'[&＆](?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);')
GALLERYINFO_NAME = 'galleryinfo.txt'
GID_FROM_NAME_RE = re.compile(r' \[(\d+)\]$')
GID_FROM_URL_RE = re.compile(r'/g/(\d+)/[0-9a-f]+/')


@dataclass
class ArchiveFixSummary:
    scanned: int = 0
    affected: int = 0
    fixed: int = 0
    renamed: int = 0
    missing_info: int = 0
    errors: int = 0


def _decode_entity(token: str, *, allow_fullwidth_amp: bool = False) -> str:
    raw = ('&' + token[1:]) if (allow_fullwidth_amp and token[0] == '＆') else token
    if raw.startswith('&#'):
        decoded = html.unescape(raw)
    else:
        decoded = html5.get(raw[1:], raw)
    return decoded if decoded != raw else token


def unescape_html_entities(text: str, *, allow_fullwidth_amp: bool = False) -> str:
    """Decode semicolon-terminated HTML character references once."""
    pattern = FILENAME_ENTITY_RE if allow_fullwidth_amp else HTML_ENTITY_RE
    return pattern.sub(
        lambda match: _decode_entity(match.group(0), allow_fullwidth_amp=allow_fullwidth_amp),
        text,
    )


def fix_galleryinfo_text(text: str) -> tuple[str, list[tuple[int, str, str]], str | None, bool]:
    """Unescape HTML entities across the entire galleryinfo.txt without other changes."""
    out_lines: list[str] = []
    changes: list[tuple[int, str, str]] = []
    unescaped_title: str | None = None
    title_changed = False
    in_header = True

    for line_no, line in enumerate(text.splitlines(keepends=True), start=1):
        new_line = unescape_html_entities(line)
        if new_line != line:
            changes.append((line_no, line.rstrip('\r\n'), new_line.rstrip('\r\n')))
        if in_header:
            if (
                not line.strip()
                or line.startswith("Uploader's Comments:")
                or line.startswith('Downloaded by E-Hentai archiver from')
            ):
                in_header = False
            elif unescaped_title is None and line.startswith('Title:'):
                unescaped_title = new_line.partition(':')[2].strip()
                title_changed = new_line != line
        out_lines.append(new_line)

    return ''.join(out_lines), changes, unescaped_title, title_changed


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


def build_renamed_path(
    archive: Path,
    unescaped_title: str | None,
    info_text: str | None,
) -> Path | None:
    """Compute the normalized destination path for an unescaped gallery title."""
    name_gid_match = GID_FROM_NAME_RE.search(archive.stem)
    gid_match = name_gid_match or (GID_FROM_URL_RE.search(info_text) if info_text else None)
    if unescaped_title:
        title_source = unescaped_title
    else:
        raw_title = archive.stem[:name_gid_match.start()] if name_gid_match else archive.stem
        title_source = unescape_html_entities(raw_title, allow_fullwidth_amp=True)
        if title_source == raw_title:
            return None

    normalized = normalize_filename(title_source)
    if not gid_match:
        return archive.with_name(f'{normalized}{archive.suffix}')

    gid = gid_match.group(1)
    suffix = f' [{gid}]{archive.suffix}'
    title_bytes = normalized.encode('utf-8')
    filename_title = title_bytes[:250 - len(suffix.encode('utf-8'))].decode('utf-8', errors='ignore').rstrip()
    return archive.with_name(f'{filename_title}{suffix}')


def rename_archive(archive: Path, destination: Path) -> None:
    """Atomically rename an archive without rewriting its contents."""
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


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def repack_archive(archive: Path, new_info: str, destination: Path, cache_dir: Path) -> None:
    """Extract an archive, replace galleryinfo.txt, repack, verify, and atomically move."""
    archive = archive.resolve()
    destination = destination.resolve()
    if destination != archive and destination.exists():
        raise FileExistsError(f'Target archive already exists: {destination}')

    archive_stat = archive.stat()
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='fix-html-', dir=cache_dir) as directory:
        extracted = Path(directory).resolve() / 'contents'
        extracted.mkdir()
        try:
            extract_result = subprocess.run(
                ['7z', 'x', '-y', str(archive), f'-o{extracted}'],
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            logger.error('7z extraction failed for {}: {}', archive, exc.stderr or exc.stdout)
            raise
        logger.debug(extract_result.stdout)
        _reject_symlinks(extracted)

        info_path = extracted / GALLERYINFO_NAME
        if not info_path.is_file():
            raise FileNotFoundError(f'{GALLERYINFO_NAME} missing after extracting {archive}')
        info_stat = info_path.stat()
        if not (info_stat.st_mode & stat.S_IWUSR):
            os.chmod(info_path, stat.S_IMODE(info_stat.st_mode) | stat.S_IWUSR)
        info_path.write_text(new_info, encoding='utf-8')
        os.chmod(info_path, stat.S_IMODE(info_stat.st_mode))
        os.utime(info_path, ns=(info_stat.st_atime_ns, info_stat.st_mtime_ns))

        with tempfile.TemporaryDirectory(prefix='repack-staging-', dir=destination.parent) as staging:
            output = Path(staging).resolve() / destination.name
            command = []
            for argument in config.archiver.cmd:
                if argument == '$dst':
                    command.append(str(output))
                elif argument == '$src':
                    command.append('.')
                else:
                    command.append(argument)
            try:
                pack_result = subprocess.run(
                    command,
                    cwd=extracted,
                    check=True,
                    text=True,
                    capture_output=True,
                )
            except subprocess.CalledProcessError as exc:
                logger.error('Archiver failed for {}: {}', archive, exc.stderr or exc.stdout)
                raise
            logger.debug(pack_result.stdout)

            if not output.is_file() or output.stat().st_size == 0:
                raise RuntimeError(f'Repacked archive is missing or empty: {output}')
            if read_galleryinfo(output) != new_info:
                raise RuntimeError(f'Verification of repacked {GALLERYINFO_NAME} failed for {archive}')
            if destination != archive and destination.exists():
                raise FileExistsError(f'Target archive already exists: {destination}')

            os.utime(output, ns=(archive_stat.st_atime_ns, archive_stat.st_mtime_ns))
            safe_move(output, destination)

    if destination != archive:
        archive.unlink()
        _sync_directory(archive.parent)


def iter_archives(paths: list[Path], summary: ArchiveFixSummary | None = None) -> list[Path]:
    """Collect archive files from the provided file and directory paths."""
    archives: list[Path] = []
    seen: set[Path] = set()
    for root in paths:
        resolved = root.resolve()
        if resolved.is_file():
            candidates = [resolved]
        elif resolved.is_dir():
            candidates = sorted(p for p in resolved.rglob('*') if p.is_file() and not p.is_symlink())
        else:
            logger.error('Path does not exist: {}', root)
            if summary is not None:
                summary.errors += 1
            continue
        for candidate in candidates:
            if candidate.suffix.lower() in ARCHIVE_SUFFIXES and candidate not in seen:
                seen.add(candidate)
                archives.append(candidate)
    return archives


def check_and_fix_archives(
    paths: list[Path],
    *,
    fix: bool = False,
    rename: bool = False,
    cache_dir: Path | None = None,
    allow_extension_mismatch: bool = False,
) -> ArchiveFixSummary:
    """Check and optionally repack archives whose galleryinfo.txt contains escaped HTML."""
    summary = ArchiveFixSummary()
    work_cache = (cache_dir or config.cache).resolve()

    for archive in iter_archives(paths, summary):
        summary.scanned += 1
        info_text: str | None = None
        new_info: str | None = None
        changes: list[tuple[int, str, str]] = []
        unescaped_title: str | None = None
        title_changed = False
        try:
            info_text = read_galleryinfo(archive)
        except (subprocess.CalledProcessError, UnicodeDecodeError) as exc:
            summary.errors += 1
            logger.error('Failed reading {} from {}: {}', GALLERYINFO_NAME, archive, exc)
            continue

        if info_text is None:
            summary.missing_info += 1
            logger.warning('No root {} in {}', GALLERYINFO_NAME, archive)
        else:
            new_info, changes, unescaped_title, title_changed = fix_galleryinfo_text(info_text)

        filename_has_entity = (
            unescape_html_entities(archive.stem, allow_fullwidth_amp=True) != archive.stem
        )
        if not changes and not filename_has_entity:
            continue

        summary.affected += 1
        if changes:
            logger.info('Escaped HTML in {}:', archive)
            for line_no, old, new in changes:
                logger.info('  line {}: {!r} -> {!r}', line_no, old, new)
        elif filename_has_entity:
            logger.info('Escaped HTML in filename of {}', archive)

        target = archive
        renamed_path: Path | None = None
        if title_changed or filename_has_entity:
            renamed_path = build_renamed_path(archive, unescaped_title, new_info or info_text)
        if renamed_path is not None and renamed_path != archive:
            if rename:
                target = renamed_path
                logger.info('  rename: {} -> {}', archive.name, target.name)
            else:
                logger.info('  suggested rename (use --rename): {} -> {}', archive.name, renamed_path.name)

        if not fix:
            continue

        if changes and new_info is not None:
            if not allow_extension_mismatch and target.suffix.lower() != config.archiver.extension.lower():
                summary.errors += 1
                logger.error(
                    'Skipping {}: extension {} does not match configured archiver.extension {} '
                    '(pass --allow-extension-mismatch to override)',
                    archive,
                    target.suffix,
                    config.archiver.extension,
                )
                continue

            try:
                repack_archive(archive, new_info, target, work_cache)
            except Exception as exc:
                summary.errors += 1
                logger.error('Failed to repack {}: {}', archive, exc)
                continue

            summary.fixed += 1
            if target != archive:
                summary.renamed += 1
            logger.info('Repacked {}', target)
        elif target != archive:
            try:
                rename_archive(archive, target)
            except Exception as exc:
                summary.errors += 1
                logger.error('Failed to rename {}: {}', archive, exc)
                continue

            summary.fixed += 1
            summary.renamed += 1
            logger.info('Renamed {} -> {}', archive.name, target.name)

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Check and fix HTML-escaped galleryinfo.txt in existing archives.',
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
        help='Extract, rewrite galleryinfo.txt, and repack affected archives (default is dry run).',
    )
    parser.add_argument(
        '--rename',
        action='store_true',
        help='When fixing, also rename the repacked archive from the unescaped title.',
    )
    parser.add_argument(
        '--cache-dir',
        type=Path,
        default=None,
        help='Temporary directory for archive extraction (default: config.cache).',
    )
    parser.add_argument(
        '--allow-extension-mismatch',
        action='store_true',
        help='Allow repacking archives whose suffix differs from config.archiver.extension.',
    )
    args = parser.parse_args(argv)

    targets = args.paths or [config.dest]
    mode = 'FIX' if args.fix else 'CHECK (dry-run)'
    logger.info('Starting archive HTML entity scan in {} mode for {}', mode, [str(p) for p in targets])

    summary = check_and_fix_archives(
        targets,
        fix=args.fix,
        rename=args.rename,
        cache_dir=args.cache_dir,
        allow_extension_mismatch=args.allow_extension_mismatch,
    )
    logger.info(
        'Done ({}): scanned={}, affected={}, fixed={}, renamed={}, missing_info={}, errors={}',
        mode,
        summary.scanned,
        summary.affected,
        summary.fixed,
        summary.renamed,
        summary.missing_info,
        summary.errors,
    )
    if not args.fix and summary.affected:
        logger.info('Re-run with --fix to rewrite galleryinfo.txt and repack affected archives.')
    logger.complete()
    return 1 if summary.errors else 0


if __name__ == '__main__':
    sys.exit(main())
