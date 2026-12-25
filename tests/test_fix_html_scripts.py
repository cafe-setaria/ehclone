import importlib.util
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ehclone.config import config
from ehclone.db.entities import Base, Category, DownloadState, Gallery, Tag, Torrent


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'


def _load_script(name: str):
    path = SCRIPTS_DIR / f'{name}.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fix_db_html = _load_script('fix_db_html')
fix_archives_html = _load_script('fix_archives_html')


@pytest.fixture
def db_session():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_db_script_check_and_fix_handles_galleries_torrents_tags_and_no_false_positives(db_session):
    updated_at = datetime(2026, 1, 1, 12, 0)
    deduped_at = datetime(2026, 1, 1, 13, 0)

    clean_tag = Tag(namespace='artist', name='a & b')
    escaped_merge_tag = Tag(namespace='artist', name='a &amp; b')
    escaped_unique_tag = Tag(namespace='other', name='rock &#039;n&#039; roll')
    escaped_dup_in_same_batch = Tag(namespace='artist', name='a &#38; b')

    g1 = Gallery(
        gid=1,
        token='aaa',
        title='A &amp; B &#039;Test&#039; &quot;Q&quot; &lt;1&gt;',
        title_jpn='[サークル] A &amp; B &#x2605;',
        uploader='Up &amp; Loader&#039;s',
        category=Category.MANGA,
        updated_at=updated_at,
        deduped_at=deduped_at,
        bittorrent=DownloadState.COMPLETED,
        tags=[clean_tag, escaped_merge_tag, escaped_unique_tag],
    )
    g2 = Gallery(
        gid=2,
        token='bbb',
        title='A&copy foo&notbar 10&times20 &notanentity; ?a=1&reg=2',
        title_jpn='Already & Clean',
        uploader='PlainUploader',
        category=Category.DOUJINSHI,
        tags=[escaped_merge_tag, escaped_dup_in_same_batch],
    )
    g3 = Gallery(gid=3, token='ccc')  # placeholder with NULL strings

    t1 = Torrent(gid=1, infohash='h1', name='[Circle] A &amp; B &#039;1&#039;.zip')
    t2 = Torrent(gid=2, infohash='h2', name='Plain & Clean A&copy.zip')

    db_session.add_all([g1, g2, g3, t1, t2])
    db_session.commit()

    # Check mode (dry run): reports issues without modifying rows.
    check_summary = fix_db_html.check_and_fix_db(db_session, fix=False, batch_size=1)
    assert check_summary.galleries_found == 1
    assert check_summary.galleries_fixed == 0
    assert check_summary.torrents_found == 1
    assert check_summary.torrents_fixed == 0
    assert check_summary.tags_found == 3
    assert check_summary.tags_fixed == 0
    assert db_session.get(Gallery, 1).title == 'A &amp; B &#039;Test&#039; &quot;Q&quot; &lt;1&gt;'
    assert db_session.get(Torrent, (1, 'h1')).name == '[Circle] A &amp; B &#039;1&#039;.zip'

    # Fix mode: unescapes affected columns, merges colliding tags, keeps timestamps & clean rows intact.
    fix_summary = fix_db_html.check_and_fix_db(db_session, fix=True, batch_size=1)
    assert fix_summary.galleries_found == 1
    assert fix_summary.galleries_fixed == 1
    assert fix_summary.torrents_found == 1
    assert fix_summary.torrents_fixed == 1
    assert fix_summary.tags_found == 3
    assert fix_summary.tags_fixed == 3
    assert fix_summary.tags_merged == 2

    db_session.expire_all()
    fixed_g1 = db_session.get(Gallery, 1)
    assert fixed_g1.title == 'A & B \'Test\' "Q" <1>'
    assert fixed_g1.title_jpn == '[サークル] A & B ★'
    assert fixed_g1.uploader == "Up & Loader's"
    assert fixed_g1.updated_at == updated_at
    assert fixed_g1.deduped_at == deduped_at
    assert fixed_g1.bittorrent == DownloadState.COMPLETED
    assert {(t.namespace, t.name) for t in fixed_g1.tags} == {
        ('artist', 'a & b'),
        ('other', "rock 'n' roll"),
    }

    fixed_g2 = db_session.get(Gallery, 2)
    assert fixed_g2.title == 'A&copy foo&notbar 10&times20 &notanentity; ?a=1&reg=2'
    assert fixed_g2.title_jpn == 'Already & Clean'
    assert {(t.namespace, t.name) for t in fixed_g2.tags} == {('artist', 'a & b')}

    assert db_session.get(Torrent, (1, 'h1')).name == "[Circle] A & B '1'.zip"
    assert db_session.get(Torrent, (2, 'h2')).name == 'Plain & Clean A&copy.zip'

    # Re-running check mode finds nothing left to fix.
    rerun = fix_db_html.check_and_fix_db(db_session, fix=False, batch_size=1)
    assert (rerun.galleries_found, rerun.torrents_found, rerun.tags_found) == (0, 0, 0)


def test_fix_galleryinfo_text_unescapes_whole_file_and_changes_nothing_else():
    original = (
        'Title:       [Circle] A &amp; B &#039;C&#039;\n'
        'Upload Time: 2025-01-02 03:04\n'
        'Uploaded By: User&amp;Name\n'
        'Downloaded:  2025-01-03 04:05\n'
        'Tags:        artist:foo &amp; bar, language:japanese\n'
        'Category:    Doujinshi\n'
        "\nUploader's Comments:\n\n"
        'Comment &amp; &#039;quote&#039; and URL https://example.org/?a=1&copy=2&reg=3 &notanentity;\n'
        '\n\nDownloaded by E-Hentai archiver from https://e-hentai.org/g/12345/abcdef0123/\n'
    )
    fixed, changes, title, title_changed = fix_archives_html.fix_galleryinfo_text(original)
    assert title_changed is True
    assert changes == [
        (1, 'Title:       [Circle] A &amp; B &#039;C&#039;', "Title:       [Circle] A & B 'C'"),
        (3, 'Uploaded By: User&amp;Name', 'Uploaded By: User&Name'),
        (5, 'Tags:        artist:foo &amp; bar, language:japanese', 'Tags:        artist:foo & bar, language:japanese'),
        (
            10,
            'Comment &amp; &#039;quote&#039; and URL https://example.org/?a=1&copy=2&reg=3 &notanentity;',
            "Comment & 'quote' and URL https://example.org/?a=1&copy=2&reg=3 &notanentity;",
        ),
    ]
    assert title == "[Circle] A & B 'C'"
    assert 'Upload Time: 2025-01-02 03:04\n' in fixed
    assert 'Downloaded:  2025-01-03 04:05\n' in fixed
    assert "Comment & 'quote' and URL https://example.org/?a=1&copy=2&reg=3 &notanentity;\n" in fixed


def test_fix_galleryinfo_text_leaves_clean_file_untouched():
    clean = (
        'Title:       A&copy Plain Title &notanentity;\n'
        'Upload Time: 2025-01-02 03:04\n'
        'Uploaded By: Someone\n'
        'Downloaded:  2025-01-03 04:05\n'
        'Tags:        language:japanese\n'
        'Category:    Manga\n'
        "\nUploader's Comments:\n\n"
        'URL https://example.org/?a=1&copy=2&times=3\n'
        '\n\nDownloaded by E-Hentai archiver from https://e-hentai.org/g/99/abcdef0123/\n'
    )
    fixed, changes, title, title_changed = fix_archives_html.fix_galleryinfo_text(clean)
    assert title_changed is False
    assert changes == []
    assert fixed == clean
    assert title == 'A&copy Plain Title &notanentity;'


def _pack_with_cmd(cmd_template: list[str], src_dir: Path, dst: Path) -> None:
    cmd = [
        str(dst) if arg == '$dst' else '.' if arg == '$src' else arg
        for arg in cmd_template
    ]
    subprocess.run(cmd, cwd=src_dir, check=True, capture_output=True, text=True)


@pytest.mark.parametrize('archiver,extension,cmd', [
    ('zip', '.cbz', ['zip', '-0', '--junk-paths', '--test', '-r', '$dst', '$src']),
    ('7z', '.cbz', ['7z', 'a', '-tzip', '$dst', '$src']),
    ('rar', '.cbr', ['rar', 'a', '-htb', '-k', '-ep', '-r', '-m0', '-oi2', '-qo', '-rr3p', '-t', '$dst', '$src']),
])
def test_archive_script_check_and_repack_across_archivers(
    tmp_path, monkeypatch, archiver, extension, cmd,
):
    if shutil.which('7z') is None or shutil.which(archiver) is None:
        pytest.skip(f'7z and {archiver} are required')

    monkeypatch.setattr(config.archiver, 'cmd', cmd)
    monkeypatch.setattr(config.archiver, 'extension', extension)
    cache_dir = tmp_path / 'cache'
    dest_dir = tmp_path / 'dest' / '2025' / '01'
    dest_dir.mkdir(parents=True)

    # Archive 1: escaped HTML in galleryinfo.txt
    src1 = tmp_path / 'src1'
    src1.mkdir()
    (src1 / '0001.jpg').write_bytes(b'image-one')
    (src1 / '0002.png').write_bytes(b'image-two')
    info1 = (
        'Title:       A &amp; B &#039;Special&#039;\n'
        'Upload Time: 2025-01-02 03:04\n'
        'Uploaded By: Up &amp; Loader\n'
        'Downloaded:  2025-01-03 04:05\n'
        'Tags:        language:japanese\n'
        'Category:    Doujinshi\n'
        "\nUploader's Comments:\n\n"
        'Comment &amp; note\n'
        '\n\nDownloaded by E-Hentai archiver from https://e-hentai.org/g/123/abcdef0123/\n'
    )
    info1_path = src1 / 'galleryinfo.txt'
    info1_path.write_text(info1, encoding='utf-8')
    # Even-second timestamp so zip's 2-second DOS timestamp resolution matches exactly.
    old_info_mtime = 1700000000
    old_arch_mtime = 1700001234
    os.utime(info1_path, (old_info_mtime, old_info_mtime))
    arch1 = dest_dir / f'A ＆amp; B ＆#039;Special＆#039; [123]{extension}'
    _pack_with_cmd(cmd, src1, arch1)
    os.utime(arch1, (old_arch_mtime, old_arch_mtime))
    arch1_before = arch1.read_bytes()

    # Archive 2: clean galleryinfo.txt
    src2 = tmp_path / 'src2'
    src2.mkdir()
    (src2 / '0001.jpg').write_bytes(b'clean-image')
    info2 = 'Title:       Clean Title\nUploaded By: Plain\n'
    (src2 / 'galleryinfo.txt').write_text(info2, encoding='utf-8')
    arch2 = dest_dir / f'Clean Title [456]{extension}'
    _pack_with_cmd(cmd, src2, arch2)
    arch2_before = arch2.read_bytes()

    # Check mode: detects arch1, touches nothing.
    check = fix_archives_html.check_and_fix_archives([tmp_path / 'dest'], fix=False, cache_dir=cache_dir)
    assert (check.scanned, check.affected, check.fixed, check.errors) == (2, 1, 0, 0)
    assert arch1.read_bytes() == arch1_before
    assert arch2.read_bytes() == arch2_before

    # Fix mode (in-place): repacks arch1, leaves arch2 untouched, preserves timestamps.
    fixed = fix_archives_html.check_and_fix_archives([tmp_path / 'dest'], fix=True, cache_dir=cache_dir)
    assert (fixed.scanned, fixed.affected, fixed.fixed, fixed.renamed, fixed.errors) == (2, 1, 1, 0, 0)
    assert arch2.read_bytes() == arch2_before
    assert list(cache_dir.iterdir()) == []
    assert sorted(dest_dir.iterdir()) == sorted([arch1, arch2])
    assert int(arch1.stat().st_mtime) == old_arch_mtime

    # Extract repacked archive and verify every file, galleryinfo.txt, and preserved timestamps.
    verify_dir = tmp_path / 'verify'
    verify_dir.mkdir()
    subprocess.run(['7z', 'x', '-y', str(arch1), f'-o{verify_dir}'], check=True, capture_output=True)
    assert sorted(p.name for p in verify_dir.iterdir()) == ['0001.jpg', '0002.png', 'galleryinfo.txt']
    assert (verify_dir / '0001.jpg').read_bytes() == b'image-one'
    assert (verify_dir / '0002.png').read_bytes() == b'image-two'
    assert int((verify_dir / 'galleryinfo.txt').stat().st_mtime) == old_info_mtime
    new_info = (verify_dir / 'galleryinfo.txt').read_text(encoding='utf-8')
    assert "Title:       A & B 'Special'\n" in new_info
    assert 'Upload Time: 2025-01-02 03:04\n' in new_info
    assert 'Uploaded By: Up & Loader\n' in new_info
    assert 'Downloaded:  2025-01-03 04:05\n' in new_info
    assert 'Comment & note\n' in new_info

    # Re-running check mode still flags the unrenamed filename until --rename is applied.
    recheck = fix_archives_html.check_and_fix_archives([tmp_path / 'dest'], fix=False, cache_dir=cache_dir)
    assert (recheck.scanned, recheck.affected, recheck.errors) == (2, 1, 0)

    # Running with fix=True, rename=True fixes the remaining full-width escaped filename.
    renamed = fix_archives_html.check_and_fix_archives(
        [tmp_path / 'dest'], fix=True, rename=True, cache_dir=cache_dir,
    )
    assert (renamed.scanned, renamed.affected, renamed.fixed, renamed.renamed, renamed.errors) == (2, 1, 1, 1, 0)
    renamed_arch1 = dest_dir / f"A ＆ B 'Special' [123]{extension}"
    assert renamed_arch1.exists() and not arch1.exists()
    assert int(renamed_arch1.stat().st_mtime) == old_arch_mtime

    final_check = fix_archives_html.check_and_fix_archives([tmp_path / 'dest'], fix=False, cache_dir=cache_dir)
    assert (final_check.scanned, final_check.affected, final_check.errors) == (2, 0, 0)


@pytest.mark.skipif(shutil.which('7z') is None, reason='7z is required')
def test_archive_script_rename_collision_and_error_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(config.archiver, 'cmd', ['7z', 'a', '-tzip', '$dst', '$src'])
    monkeypatch.setattr(config.archiver, 'extension', '.cbz')
    cache_dir = tmp_path / 'cache'
    dest_dir = tmp_path / 'dest'
    dest_dir.mkdir()

    # Affected archive to rename
    arch = dest_dir / 'A ＆amp; B [123].cbz'
    with zipfile.ZipFile(arch, 'w') as zf:
        zf.writestr('0001.jpg', b'img')
        zf.writestr('galleryinfo.txt', 'Title:       A &amp; B\nUploaded By: User\n')

    # Missing galleryinfo.txt archive
    no_info = dest_dir / 'NoInfo [200].cbz'
    with zipfile.ZipFile(no_info, 'w') as zf:
        zf.writestr('0001.jpg', b'img')

    # Corrupt archive
    corrupt = dest_dir / 'Corrupt [300].cbz'
    corrupt.write_bytes(b'not an archive')

    # Extension mismatch archive (.cbr when archiver.extension is .cbz)
    mismatch = dest_dir / 'Mismatch [400].cbr'
    with zipfile.ZipFile(mismatch, 'w') as zf:
        zf.writestr('0001.jpg', b'img')
        zf.writestr('galleryinfo.txt', 'Title:       X &amp; Y\n')

    # Pre-create collision target first to verify refusal to overwrite.
    collision = dest_dir / 'A ＆ B [123].cbz'
    collision.write_bytes(b'existing-target')
    res_collision = fix_archives_html.check_and_fix_archives(
        [arch], fix=True, rename=True, cache_dir=cache_dir,
    )
    assert res_collision.errors == 1
    assert res_collision.fixed == 0
    assert collision.read_bytes() == b'existing-target'
    assert arch.exists()

    # Remove collision and run across the full directory.
    collision.unlink()
    res = fix_archives_html.check_and_fix_archives(
        [dest_dir], fix=True, rename=True, cache_dir=cache_dir,
    )
    assert res.scanned == 4
    assert res.affected == 2
    assert res.fixed == 1
    assert res.renamed == 1
    assert res.missing_info == 1
    assert res.errors == 2  # corrupt + mismatch
    assert not arch.exists()
    assert collision.exists()
    with zipfile.ZipFile(collision) as zf:
        assert zf.read('0001.jpg') == b'img'
        assert zf.read('galleryinfo.txt').decode('utf-8') == 'Title:       A & B\nUploaded By: User\n'


def test_archive_script_fixes_fullwidth_escaped_filenames_without_repack(tmp_path, monkeypatch):
    monkeypatch.setattr(config.archiver, 'cmd', ['7z', 'a', '-tzip', '$dst', '$src'])
    monkeypatch.setattr(config.archiver, 'extension', '.cbz')
    cache_dir = tmp_path / 'cache'
    dest_dir = tmp_path / 'dest'
    dest_dir.mkdir()

    # Case 1: galleryinfo.txt already clean, filename still has full-width normalized escapes
    # Note: mismatch extension (.cbr vs .cbz) is still allowed when only renaming (no repack).
    clean_info_arch = dest_dir / 'A ＆amp; B ＆#039;C＆#039; ＆lt;1＆gt; ＆quot;Q＆quot; [123].cbr'
    with zipfile.ZipFile(clean_info_arch, 'w') as zf:
        zf.writestr('0001.jpg', b'img1')
        zf.writestr('galleryinfo.txt', 'Title:       A & B \'C\' <1> "Q"\nUploaded By: User\n')
    old_mtime = 1700002222
    os.utime(clean_info_arch, (old_mtime, old_mtime))
    orig_bytes = clean_info_arch.read_bytes()

    # Case 2: missing galleryinfo.txt, filename has full-width normalized escapes
    missing_info_arch = dest_dir / 'X ＆amp; Y ＆#x2605; ＆notanentity; [200].cbz'
    with zipfile.ZipFile(missing_info_arch, 'w') as zf:
        zf.writestr('0001.jpg', b'img2')

    # Case 3: comment-only entity + legacy "[ (Bar) ]" in clean title should NOT rename
    comment_only_arch = dest_dir / 'Foo [ (Bar) ] [300].cbz'
    with zipfile.ZipFile(comment_only_arch, 'w') as zf:
        zf.writestr('0001.jpg', b'img3')
        zf.writestr(
            'galleryinfo.txt',
            "Title:       Foo [ (Bar) ]\n\nUploader's Comments:\n\nHi &amp;\n",
        )

    check = fix_archives_html.check_and_fix_archives([dest_dir], fix=False, cache_dir=cache_dir)
    assert (check.scanned, check.affected, check.fixed, check.missing_info, check.errors) == (3, 3, 0, 1, 0)

    # Fix without --rename: only repacks comment_only_arch, leaves clean-info filenames untouched.
    no_rename = fix_archives_html.check_and_fix_archives([dest_dir], fix=True, rename=False, cache_dir=cache_dir)
    assert (no_rename.affected, no_rename.fixed, no_rename.renamed, no_rename.errors) == (3, 1, 0, 0)
    assert comment_only_arch.exists()
    assert clean_info_arch.exists()
    assert missing_info_arch.exists()

    # Fix with --rename: renames both filename-only cases without repacking, preserves bytes & mtime.
    renamed = fix_archives_html.check_and_fix_archives([dest_dir], fix=True, rename=True, cache_dir=cache_dir)
    assert (renamed.scanned, renamed.affected, renamed.fixed, renamed.renamed, renamed.errors) == (3, 2, 2, 2, 0)

    expected_1 = dest_dir / "A ＆ B 'C' ＜1＞ 'Q' [123].cbr"
    expected_2 = dest_dir / 'X ＆ Y ☆ ＆notanentity; [200].cbz'
    assert not clean_info_arch.exists()
    assert not missing_info_arch.exists()
    assert expected_1.read_bytes() == orig_bytes
    assert int(expected_1.stat().st_mtime) == old_mtime
    assert expected_2.exists()
    assert comment_only_arch.exists()


def test_archive_script_handles_readonly_galleryinfo_in_rar(tmp_path, monkeypatch):
    if shutil.which('7z') is None or shutil.which('rar') is None:
        pytest.skip('7z and rar are required')

    cmd = ['rar', 'a', '-htb', '-k', '-ep', '-r', '-m0', '-oi2', '-qo', '-rr3p', '-t', '$dst', '$src']
    monkeypatch.setattr(config.archiver, 'cmd', cmd)
    monkeypatch.setattr(config.archiver, 'extension', '.cbr')
    cache_dir = tmp_path / 'cache'
    dest_dir = tmp_path / 'dest'
    dest_dir.mkdir()

    src = tmp_path / 'src'
    src.mkdir()
    (src / '0001.jpg').write_bytes(b'img')
    info_path = src / 'galleryinfo.txt'
    info_path.write_text('Title:       A &amp; B\nUploaded By: U\n', encoding='utf-8')
    os.chmod(info_path, 0o444)
    arch = dest_dir / 'A ＆amp; B [999].cbr'
    _pack_with_cmd(cmd, src, arch)

    res = fix_archives_html.check_and_fix_archives([arch], fix=True, rename=True, cache_dir=cache_dir)
    assert (res.scanned, res.affected, res.fixed, res.renamed, res.errors) == (1, 1, 1, 1, 0)
    target = dest_dir / 'A ＆ B [999].cbr'
    assert target.exists() and not arch.exists()
    assert fix_archives_html.read_galleryinfo(target) == 'Title:       A & B\nUploaded By: U\n'
