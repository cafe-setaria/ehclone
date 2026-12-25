"""Check and fix HTML-escaped metadata stored from E-Hentai api.php."""

from __future__ import annotations

import argparse
import html
import re
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from html.entities import html5

from sqlalchemy import or_, tuple_
from sqlalchemy.orm import Session

from ehclone.db.entities import Gallery, Tag, Torrent, gallery_tag
from ehclone.db.locking import application_lock
from ehclone.db.session import engine, session_generator
from ehclone.logger import gallery_logger, logger


# Require a trailing semicolon so already-unescaped text containing bare HTML5
# legacy entity prefixes (e.g. "A&copy", "foo&notbar", "?a=1&reg=2") is untouched.
HTML_ENTITY_RE = re.compile(r'&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);')


@dataclass
class DBFixSummary:
    galleries_found: int = 0
    galleries_fixed: int = 0
    torrents_found: int = 0
    torrents_fixed: int = 0
    tags_found: int = 0
    tags_fixed: int = 0
    tags_merged: int = 0


def _replace_entity(match: re.Match[str]) -> str:
    token = match.group(0)
    if token.startswith('&#'):
        return html.unescape(token)
    return html5.get(token[1:], token)


def unescape_html_entities(text: str) -> str:
    """Decode semicolon-terminated HTML character references once."""
    return HTML_ENTITY_RE.sub(_replace_entity, text)


def _fix_galleries(session: Session, *, fix: bool, batch_size: int, summary: DBFixSummary) -> None:
    last_gid = -1
    fields = ('title', 'title_jpn', 'uploader')
    while True:
        rows = (
            session.query(Gallery)
            .filter(
                Gallery.gid > last_gid,
                or_(
                    Gallery.title.like('%&%;%'),
                    Gallery.title_jpn.like('%&%;%'),
                    Gallery.uploader.like('%&%;%'),
                ),
            )
            .order_by(Gallery.gid)
            .limit(batch_size)
            .all()
        )
        if not rows:
            break

        batch_changed = False
        for gallery in rows:
            last_gid = gallery.gid
            changes: list[tuple[str, str, str]] = []
            for field in fields:
                value = getattr(gallery, field)
                if value is None:
                    continue
                unescaped = unescape_html_entities(value)
                if unescaped != value:
                    changes.append((field, value, unescaped))
            if not changes:
                continue

            summary.galleries_found += 1
            log = gallery_logger(gallery.gid, gallery.token)
            for field, old, new in changes:
                log.info('gallery.{}: {!r} -> {!r}', field, old, new)
                if fix:
                    setattr(gallery, field, new)
            if fix:
                summary.galleries_fixed += 1
                batch_changed = True

        if fix and batch_changed:
            session.commit()
        for row in rows:
            if row in session:
                session.expunge(row)


def _fix_torrents(session: Session, *, fix: bool, batch_size: int, summary: DBFixSummary) -> None:
    last_key: tuple[int, str] | None = None
    while True:
        query = session.query(Torrent).filter(Torrent.name.like('%&%;%'))
        if last_key is not None:
            query = query.filter(tuple_(Torrent.gid, Torrent.infohash) > last_key)
        rows = query.order_by(Torrent.gid, Torrent.infohash).limit(batch_size).all()
        if not rows:
            break

        batch_changed = False
        for torrent in rows:
            last_key = (torrent.gid, torrent.infohash)
            if torrent.name is None:
                continue
            unescaped = unescape_html_entities(torrent.name)
            if unescaped == torrent.name:
                continue

            summary.torrents_found += 1
            gallery_logger(torrent.gid, None).info(
                'torrent.name ({}): {!r} -> {!r}',
                torrent.infohash,
                torrent.name,
                unescaped,
            )
            if fix:
                torrent.name = unescaped
                summary.torrents_fixed += 1
                batch_changed = True

        if fix and batch_changed:
            session.commit()
        for row in rows:
            if row in session:
                session.expunge(row)


def _fix_tags(session: Session, *, fix: bool, batch_size: int, summary: DBFixSummary) -> None:
    last_id = -1
    while True:
        rows = (
            session.query(Tag)
            .filter(
                Tag.id > last_id,
                or_(
                    Tag.namespace.like('%&%;%'),
                    Tag.name.like('%&%;%'),
                ),
            )
            .order_by(Tag.id)
            .limit(batch_size)
            .all()
        )
        if not rows:
            break

        batch_changed = False
        for tag in rows:
            last_id = tag.id
            new_namespace = unescape_html_entities(tag.namespace)
            new_name = unescape_html_entities(tag.name)
            if (new_namespace, new_name) == (tag.namespace, tag.name):
                continue

            summary.tags_found += 1
            logger.info(
                'tag #{}: {!r} -> {!r}',
                tag.id,
                f'{tag.namespace}:{tag.name}',
                f'{new_namespace}:{new_name}',
            )
            if not fix:
                continue

            existing = (
                session.query(Tag)
                .filter(
                    Tag.namespace == new_namespace,
                    Tag.name == new_name,
                    Tag.id != tag.id,
                )
                .one_or_none()
            )
            if existing is not None:
                linked_gids = {
                    gid for gid, in session.execute(
                        gallery_tag.select()
                        .with_only_columns(gallery_tag.c.gallery_gid)
                        .where(gallery_tag.c.tag_id == tag.id)
                    )
                }
                existing_gids = {
                    gid for gid, in session.execute(
                        gallery_tag.select()
                        .with_only_columns(gallery_tag.c.gallery_gid)
                        .where(gallery_tag.c.tag_id == existing.id)
                    )
                }
                session.execute(gallery_tag.delete().where(gallery_tag.c.tag_id == tag.id))
                to_insert = sorted(linked_gids - existing_gids)
                if to_insert:
                    session.execute(
                        gallery_tag.insert(),
                        [{'gallery_gid': gid, 'tag_id': existing.id} for gid in to_insert],
                    )
                session.delete(tag)
                session.flush()
                summary.tags_merged += 1
            else:
                tag.namespace = new_namespace
                tag.name = new_name
                session.flush()
            summary.tags_fixed += 1
            batch_changed = True

        if fix and batch_changed:
            session.commit()
        for row in rows:
            if row in session:
                session.expunge(row)


def check_and_fix_db(session: Session, *, fix: bool = False, batch_size: int = 500) -> DBFixSummary:
    """Scan and optionally unescape HTML entities in gallery, torrent, and tag text."""
    if batch_size < 1:
        raise ValueError('batch_size must be at least 1')
    summary = DBFixSummary()
    _fix_galleries(session, fix=fix, batch_size=batch_size, summary=summary)
    _fix_torrents(session, fix=fix, batch_size=batch_size, summary=summary)
    _fix_tags(session, fix=fix, batch_size=batch_size, summary=summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Check and fix HTML-escaped text in the ehclone database.',
    )
    parser.add_argument(
        '--fix',
        action='store_true',
        help='Apply fixes to the database (default is check-only dry run).',
    )
    parser.add_argument(
        '--batch-size',
        type=int,
        default=500,
        help='Number of candidate rows processed per batch (default: 500).',
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error('--batch-size must be at least 1')

    mode = 'FIX' if args.fix else 'CHECK (dry-run)'
    logger.info('Starting database HTML entity scan in {} mode', mode)

    lock_ctx = (
        application_lock()
        if args.fix and engine.dialect.name == 'postgresql'
        else nullcontext(True)
    )
    try:
        with lock_ctx as acquired:
            if not acquired:
                logger.error('Another ehclone instance holds the application lock; aborting')
                return 1
            with session_generator() as session:
                summary = check_and_fix_db(session, fix=args.fix, batch_size=args.batch_size)
    finally:
        logger.complete()

    logger.info(
        'Done ({}): galleries found={}, fixed={}; torrents found={}, fixed={}; '
        'tags found={}, fixed={}, merged={}',
        mode,
        summary.galleries_found,
        summary.galleries_fixed,
        summary.torrents_found,
        summary.torrents_fixed,
        summary.tags_found,
        summary.tags_fixed,
        summary.tags_merged,
    )
    if not args.fix and (summary.galleries_found or summary.torrents_found or summary.tags_found):
        logger.info('Re-run with --fix to apply database updates.')
    logger.complete()
    return 0


if __name__ == '__main__':
    sys.exit(main())
