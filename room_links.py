"""Collect web links from room messages without fetching their targets."""
from urllib.parse import urlsplit

from markdown_it import MarkdownIt


markdown = MarkdownIt('default', {'html': False, 'linkify': True})
markdown.linkify.set({'fuzzy_email': False}).add('ftp:', None)
SCHEMES = ('http://', 'https://')


def links_in(body):
    if not markdown.linkify.pretest(body):
        return
    for block in markdown.parse(body):
        tokens = iter(block.children or [])
        for token in tokens:
            if token.type != 'link_open':
                continue
            url = token.attrGet('href') or ''
            if not url.lower().startswith(SCHEMES):
                continue
            try:
                # Check that the address is usable as a web URL.
                parsed = urlsplit(url)
                host = parsed.hostname
                _ = parsed.port
            except ValueError:
                continue
            if not host:
                continue
            label = []
            for child in tokens:
                if child.type == 'link_close':
                    break
                if child.type in ('text', 'code_inline', 'image'):
                    label.append(child.content)
                elif child.type in ('softbreak', 'hardbreak'):
                    label.append(' ')
            name = ''.join(label).strip() if not token.markup else ''
            yield url, name[:200] or host, host


def remember(db, room, author, created, body):
    added = db.executemany('INSERT INTO room_links(room,url,name,host,author,created) VALUES(?,?,?,?,?,?) '
                           'ON CONFLICT(room,url) DO NOTHING',
                           ((room, url, name, host, author, created) for url, name, host in links_in(body)))
    if added.rowcount > 0:
        db.execute('UPDATE rooms SET catalog_revision=catalog_revision+1 WHERE code=?', (room,))


def backfill(db):
    for room, author, created, body in db.execute(
        "SELECT room,author,created,body FROM messages WHERE kind IN ('text','share') ORDER BY id"
    ):
        remember(db, room, author, created, body)


def catalog(db, room):
    return [dict(row) for row in db.execute(
        "SELECT id,url,name,host,author,created,'link' AS kind,'link' AS entry_kind FROM room_links "
        'WHERE room=? ORDER BY created DESC,id DESC', (room,))]
