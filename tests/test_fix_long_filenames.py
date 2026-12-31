import importlib.util
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from ehclone.core.validator import normalize_filename


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'


def _load_script(name: str):
    path = SCRIPTS_DIR / f'{name}.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fix_long_filenames = _load_script('fix_long_filenames')


def _make_archive(path: Path, galleryinfo: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('0001.jpg', b'image-bytes')
        if galleryinfo is not None:
            archive.writestr('galleryinfo.txt', galleryinfo)


@pytest.mark.skipif(shutil.which('7z') is None, reason='7z is required')
def test_fix_long_filenames_dry_run_and_apply(tmp_path):
    root = tmp_path / 'dest' / '2026' / '01'

    # Short archive: skipped before reading galleryinfo.txt.
    short_archive = root / 'Short title [111111].cbz'
    _make_archive(short_archive, None)

    # Long archive truncated by the old 250-byte rule (~237 bytes of head only).
    full_title = 'A' * 200 + 'M' * 40 + 'Z' * 30
    old_name = f'{full_title[:237]} [123456].cbz'
    old_archive = root / old_name
    _make_archive(
        old_archive,
        (
            f'Title:       {full_title}\n'
            'Upload Time: 2026-01-01 00:00\n'
            '\n\nDownloaded by E-Hentai archiver from https://e-hentai.org/g/123456/abcdef0123/\n'
        ),
    )

    # Already-normalized long archive (> 230 bytes total with suffix): no change needed.
    compliant_title = 'B' * 200 + 'X' * 50 + 'Y' * 30
    compliant_name = f'{normalize_filename(compliant_title)} [654321].cbz'
    assert len(compliant_name.encode('utf-8')) > 230
    compliant_archive = root / compliant_name
    _make_archive(
        compliant_archive,
        f'Title:       {compliant_title}\nCategory:    Manga\n',
    )

    # Dry run does not modify files.
    dry_summary = fix_long_filenames.check_and_fix_long_filenames([tmp_path / 'dest'], fix=False)
    assert dry_summary.scanned == 3
    assert dry_summary.candidates == 2
    assert dry_summary.affected == 1
    assert dry_summary.renamed == 0
    assert dry_summary.errors == 0
    assert old_archive.exists()

    # Apply renames the affected archive.
    expected = root / f'{normalize_filename(full_title)} [123456].cbz'
    fix_summary = fix_long_filenames.check_and_fix_long_filenames([tmp_path / 'dest'], fix=True)
    assert fix_summary.scanned == 3
    assert fix_summary.candidates == 2
    assert fix_summary.affected == 1
    assert fix_summary.renamed == 1
    assert fix_summary.errors == 0
    assert not old_archive.exists()
    assert expected.exists()
    assert compliant_archive.exists()
    assert short_archive.exists()
    with zipfile.ZipFile(expected) as archive:
        assert archive.read('0001.jpg') == b'image-bytes'

    # Re-running is a no-op.
    rerun = fix_long_filenames.check_and_fix_long_filenames([tmp_path / 'dest'], fix=True)
    assert rerun.affected == 0
    assert rerun.renamed == 0


@pytest.mark.skipif(shutil.which('7z') is None, reason='7z is required')
def test_fix_long_filenames_handles_collision_missing_info_and_url_gid(tmp_path):
    full_title = 'あ' * 99 + 'end'
    expected_name = f'{normalize_filename(full_title)} [777777].cbz'

    # Archive without [gid] in filename recovers gid from galleryinfo.txt URL.
    no_gid_archive = tmp_path / f'{"あ" * 78}.cbz'
    assert len(no_gid_archive.name.encode('utf-8')) > 230
    _make_archive(
        no_gid_archive,
        (
            f'Title:       {full_title}\n'
            '\n\nDownloaded by E-Hentai archiver from https://exhentai.org/g/777777/0123456789/\n'
        ),
    )

    # Archive missing galleryinfo.txt is counted under missing_info.
    missing_info_archive = tmp_path / f'{"C" * 235} [888888].cbz'
    _make_archive(missing_info_archive, None)

    summary = fix_long_filenames.check_and_fix_long_filenames([tmp_path], fix=True)
    assert summary.renamed == 1
    assert summary.missing_info == 1
    assert summary.errors == 0
    assert (tmp_path / expected_name).exists()

    # Collision with an existing file is reported as an error without overwriting.
    colliding = tmp_path / f'{"D" * 235} [777777].cbz'
    _make_archive(colliding, f'Title:       {full_title}\n')
    collision_summary = fix_long_filenames.check_and_fix_long_filenames([colliding], fix=True)
    assert collision_summary.affected == 1
    assert collision_summary.renamed == 0
    assert collision_summary.errors == 1
    assert colliding.exists()
    assert (tmp_path / expected_name).exists()
