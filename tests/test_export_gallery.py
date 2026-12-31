import importlib.util
import sqlite3
import sys
from compression import zstd
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ehclone.db.entities import Base, Category, DownloadState, Gallery, Thumb


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
EXPECTED_SCHEMA = [
    '0|gid|INTEGER|0||1',
    '1|title|TEXT|0||0',
    '2|title_jpn|TEXT|0||0',
    '3|category|TEXT|0||0',
    '4|thumb_url|TEXT|0||0',
    '5|uploader|TEXT|0||0',
    '6|posted_at|TEXT|0||0',
    '7|filecount|INTEGER|0||0',
    '8|filesize|INTEGER|0||0',
    '9|expunged|INTEGER|0||0',
    '10|rating|INTEGER|0||0',
    '11|first_gid|INTEGER|0||0',
    '12|dupe_with|INTEGER|0||0',
]


def _load_script(name: str):
    path = SCRIPTS_DIR / f'{name}.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


export_gallery = _load_script('export_gallery')


@pytest.fixture
def db_session():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _decompress_sqlite(zst_path: Path, dst_path: Path) -> sqlite3.Connection:
    with zstd.open(zst_path, 'rb') as fin:
        dst_path.write_bytes(fin.read())
    return sqlite3.connect(dst_path)


def test_export_galleries_by_year_matches_schema_and_partitions_by_year(db_session, tmp_path):
    t1 = Thumb(url='https://example.com/t1.jpg')
    t2 = Thumb(url='https://example.com/t2.jpg')
    g1 = Gallery(
        gid=100,
        token='tok100',
        title='First Gallery',
        title_jpn='最初のギャラリー',
        category=Category.DOUJINSHI,
        thumb=t1,
        uploader='alice',
        posted_at=datetime(2024, 1, 1, 0, 0, 0),
        filecount=24,
        filesize=12345678,
        expunged=False,
        rating=450,
        first_gid=None,
        dupe_with=None,
        bittorrent=DownloadState.COMPLETED,
    )
    g2 = Gallery(
        gid=200,
        token='tok200',
        title='Second Gallery',
        title_jpn=None,
        category=Category.ARTIST_CG,
        thumb=t2,
        uploader=None,
        posted_at=datetime(2024, 12, 31, 23, 59, 59),
        filecount=10,
        filesize=987654,
        expunged=True,
        rating=325,
        first_gid=100,
        dupe_with=100,
    )
    g3 = Gallery(
        gid=300,
        token='tok300',
        title='Next Year Gallery',
        title_jpn='来年のギャラリー',
        category=Category.MANGA,
        thumb=t1,
        uploader='bob',
        posted_at=datetime(2025, 6, 15, 12, 34, 56),
        filecount=42,
        filesize=5555555,
        expunged=None,
        rating=500,
        first_gid=None,
        dupe_with=None,
    )
    g_null = Gallery(gid=400, token='tok400')  # placeholder with posted_at=None

    db_session.add_all([t1, t2, g1, g2, g3, g_null])
    db_session.commit()

    out_dir = tmp_path / 'exports'
    summary = export_gallery.export_galleries_by_year(db_session, out_dir, batch_size=1)

    assert summary.years_exported == {2024: 2, 2025: 1}
    assert summary.skipped_years == []
    assert summary.skipped_null_posted == 1

    conn_2024 = _decompress_sqlite(out_dir / 'gallery_2024.sqlite3.zst', tmp_path / '2024.sqlite3')
    try:
        table_info = [
            '|'.join('' if col is None else str(col) for col in row)
            for row in conn_2024.execute('PRAGMA table_info(gallery)').fetchall()
        ]
        assert table_info == EXPECTED_SCHEMA

        rows_2024 = conn_2024.execute('SELECT * FROM gallery ORDER BY gid').fetchall()
        assert rows_2024 == [
            (
                100,
                'First Gallery',
                '最初のギャラリー',
                'Doujinshi',
                'https://example.com/t1.jpg',
                'alice',
                '2024-01-01 00:00:00',
                24,
                12345678,
                0,
                450,
                None,
                None,
            ),
            (
                200,
                'Second Gallery',
                None,
                'Artist CG',
                'https://example.com/t2.jpg',
                None,
                '2024-12-31 23:59:59',
                10,
                987654,
                1,
                325,
                100,
                100,
            ),
        ]
    finally:
        conn_2024.close()

    conn_2025 = _decompress_sqlite(out_dir / 'gallery_2025.sqlite3.zst', tmp_path / '2025.sqlite3')
    try:
        rows_2025 = conn_2025.execute('SELECT * FROM gallery ORDER BY gid').fetchall()
        assert rows_2025 == [
            (
                300,
                'Next Year Gallery',
                '来年のギャラリー',
                'Manga',
                'https://example.com/t1.jpg',
                'bob',
                '2025-06-15 12:34:56',
                42,
                5555555,
                None,
                500,
                None,
                None,
            ),
        ]
    finally:
        conn_2025.close()


def test_export_galleries_by_year_filters_years_and_skip_existing(db_session, tmp_path):
    db_session.add_all([
        Gallery(gid=1, token='a', title='2023', posted_at=datetime(2023, 5, 1, 0, 0)),
        Gallery(gid=2, token='b', title='2024', posted_at=datetime(2024, 5, 1, 0, 0)),
    ])
    db_session.commit()

    out_dir = tmp_path / 'out'
    first = export_gallery.export_galleries_by_year(db_session, out_dir, years=[2023, 2026])
    assert first.years_exported == {2023: 1}
    assert first.skipped_years == [2026]
    assert (out_dir / 'gallery_2023.sqlite3.zst').exists()
    assert not (out_dir / 'gallery_2024.sqlite3.zst').exists()
    assert not (out_dir / 'gallery_2026.sqlite3.zst').exists()

    second = export_gallery.export_galleries_by_year(
        db_session,
        out_dir,
        skip_existing=True,
    )
    assert second.years_exported == {2024: 1}
    assert second.skipped_years == [2023]
    assert (out_dir / 'gallery_2024.sqlite3.zst').exists()


def test_main_cli_exports_requested_year(db_session, tmp_path, monkeypatch):
    from contextlib import contextmanager

    db_session.add(Gallery(gid=10, token='t', title='CLI Test', posted_at=datetime(2025, 3, 4, 5, 6, 7)))
    db_session.commit()

    @contextmanager
    def _fake_session_generator():
        yield db_session

    monkeypatch.setattr(export_gallery, 'session_generator', _fake_session_generator)

    out_dir = tmp_path / 'cli_out'
    rc = export_gallery.main(['-o', str(out_dir), '--year', '2025', '--batch-size', '10', '--level', '1'])
    assert rc == 0
    assert (out_dir / 'gallery_2025.sqlite3.zst').exists()
