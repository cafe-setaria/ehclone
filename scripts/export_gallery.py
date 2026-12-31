#!/usr/bin/env python3

"""Export the gallery table to yearly Zstandard-compressed SQLite databases."""

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from compression import zstd
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import extract
from sqlalchemy.orm import Session

from ehclone.config import Category
from ehclone.db.entities import Gallery
from ehclone.db.session import session_generator
from ehclone.logger import logger


CREATE_GALLERY_TABLE_SQL = """
CREATE TABLE gallery (
    gid INTEGER PRIMARY KEY,
    title TEXT,
    title_jpn TEXT,
    category TEXT,
    thumb_url TEXT,
    uploader TEXT,
    posted_at TEXT,
    filecount INTEGER,
    filesize INTEGER,
    expunged INTEGER,
    rating INTEGER,
    first_gid INTEGER,
    dupe_with INTEGER
)
"""

INSERT_GALLERY_SQL = """
INSERT INTO gallery (
    gid,
    title,
    title_jpn,
    category,
    thumb_url,
    uploader,
    posted_at,
    filecount,
    filesize,
    expunged,
    rating,
    first_gid,
    dupe_with
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

GALLERY_COLUMNS = (
    Gallery.gid,
    Gallery.title,
    Gallery.title_jpn,
    Gallery.category,
    Gallery.thumb_url,
    Gallery.uploader,
    Gallery.posted_at,
    Gallery.filecount,
    Gallery.filesize,
    Gallery.expunged,
    Gallery.rating,
    Gallery.first_gid,
    Gallery.dupe_with,
)

COPY_CHUNK_SIZE = 1024 * 1024


@dataclass
class ExportSummary:
    years_exported: dict[int, int] = field(default_factory=dict)
    skipped_years: list[int] = field(default_factory=list)
    skipped_null_posted: int = 0


def _serialize_row(row: tuple) -> tuple:
    (
        gid,
        title,
        title_jpn,
        category,
        thumb_url,
        uploader,
        posted_at,
        filecount,
        filesize,
        expunged,
        rating,
        first_gid,
        dupe_with,
    ) = row
    return (
        gid,
        title,
        title_jpn,
        category.value if isinstance(category, Category) else category,
        thumb_url,
        uploader,
        posted_at.isoformat(sep=' ') if isinstance(posted_at, datetime) else posted_at,
        filecount,
        filesize,
        int(expunged) if expunged is not None else None,
        rating,
        first_gid,
        dupe_with,
    )


def _get_available_years(session: Session) -> list[int]:
    rows = (
        session.query(extract('year', Gallery.posted_at))
        .filter(Gallery.posted_at.isnot(None))
        .distinct()
        .all()
    )
    return sorted(int(year) for (year,) in rows if year is not None)


def _compress_file(src: Path, dst: Path, *, level: int) -> None:
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f'.{dst.name}.', suffix='.tmp', dir=dst.parent)
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        with src.open('rb') as fin, zstd.open(tmp_path, 'wb', level=level) as fout:
            shutil.copyfileobj(fin, fout, length=COPY_CHUNK_SIZE)
        os.replace(tmp_path, dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def export_year(
    session: Session,
    year: int,
    output_path: Path,
    *,
    batch_size: int = 5000,
    level: int = 3,
) -> int:
    """Export all galleries posted in `year` to a zstd-compressed SQLite file.

    Returns the number of exported rows. If no rows exist for `year`, no output
    file is created and 0 is returned.
    """
    if batch_size < 1:
        raise ValueError('batch_size must be at least 1')

    start = datetime(year, 1, 1)
    end = datetime(year + 1, 1, 1)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f'ehclone-export-{year}-', dir=output_path.parent) as tmp_dir:
        sqlite_path = Path(tmp_dir) / f'gallery_{year}.sqlite3'
        conn = sqlite3.connect(sqlite_path)
        exported = 0
        try:
            conn.execute('PRAGMA journal_mode = OFF')
            conn.execute('PRAGMA synchronous = OFF')
            conn.execute(CREATE_GALLERY_TABLE_SQL)

            last_gid = -1
            while True:
                rows = (
                    session.query(*GALLERY_COLUMNS)
                    .filter(
                        Gallery.gid > last_gid,
                        Gallery.posted_at >= start,
                        Gallery.posted_at < end,
                    )
                    .order_by(Gallery.gid)
                    .limit(batch_size)
                    .all()
                )
                if not rows:
                    break

                conn.executemany(INSERT_GALLERY_SQL, [_serialize_row(row) for row in rows])
                exported += len(rows)
                last_gid = rows[-1][0]

            conn.commit()
        finally:
            conn.close()

        if exported == 0:
            return 0

        _compress_file(sqlite_path, output_path, level=level)

    return exported


def export_galleries_by_year(
    session: Session,
    output_dir: Path,
    *,
    years: list[int] | None = None,
    batch_size: int = 5000,
    level: int = 3,
    skip_existing: bool = False,
) -> ExportSummary:
    """Export the gallery table partitioned by posted_at year."""
    if batch_size < 1:
        raise ValueError('batch_size must be at least 1')

    output_dir.mkdir(parents=True, exist_ok=True)
    summary = ExportSummary()

    if years is None:
        target_years = _get_available_years(session)
        summary.skipped_null_posted = (
            session.query(Gallery.gid)
            .filter(Gallery.posted_at.is_(None))
            .count()
        )
    else:
        target_years = sorted(set(years))

    for year in target_years:
        output_path = output_dir / f'gallery_{year}.sqlite3.zst'
        if skip_existing and output_path.exists():
            logger.info('Skipping year {} ({} already exists)', year, output_path)
            summary.skipped_years.append(year)
            continue

        count = export_year(
            session,
            year,
            output_path,
            batch_size=batch_size,
            level=level,
        )
        if count == 0:
            logger.warning('No galleries found for year {}; skipping', year)
            summary.skipped_years.append(year)
            continue

        summary.years_exported[year] = count
        logger.info('Exported {} galleries for year {} -> {}', count, year, output_path)

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Export the ehclone gallery table to yearly zstd-compressed SQLite3 databases.',
    )
    parser.add_argument(
        '-o',
        '--output-dir',
        type=Path,
        default=Path('.'),
        help='Directory to write gallery_<year>.sqlite3.zst files (default: current directory).',
    )
    parser.add_argument(
        '--year',
        type=int,
        action='append',
        dest='years',
        help='Export only the specified year (repeatable; default: all years in database).',
    )
    parser.add_argument(
        '--batch-size',
        type=int,
        default=5000,
        help='Number of rows fetched per batch (default: 5000).',
    )
    parser.add_argument(
        '--level',
        type=int,
        default=3,
        help='Zstandard compression level (default: 3).',
    )
    parser.add_argument(
        '--skip-existing',
        action='store_true',
        help='Skip years whose output file already exists.',
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error('--batch-size must be at least 1')

    logger.info('Starting gallery export to {}', args.output_dir)
    try:
        with session_generator() as session:
            summary = export_galleries_by_year(
                session,
                args.output_dir,
                years=args.years,
                batch_size=args.batch_size,
                level=args.level,
                skip_existing=args.skip_existing,
            )
    finally:
        logger.complete()

    total_rows = sum(summary.years_exported.values())
    logger.info(
        'Done: exported {} rows across {} year(s); skipped years={}; null posted_at rows={}',
        total_rows,
        len(summary.years_exported),
        summary.skipped_years,
        summary.skipped_null_posted,
    )
    logger.complete()
    return 0


if __name__ == '__main__':
    sys.exit(main())
