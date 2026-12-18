import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import traceback
import unicodedata
from collections import deque
from contextlib import closing
from http import HTTPStatus
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote
from wsgiref.simple_server import make_server
from wsgiref.util import FileWrapper

import assets
import room_links
from assets import Problem, require
from tex_worker import ENGINES, request_pdf

ROOT = Path(__file__).resolve().parent
PRESENCE = 90
MAX_CLOSE_AT = 253402300799  # 9999-12-31T23:59:59Z
LAST_MESSAGE = 2**63 - 1
CHAT_SEARCH_PAGE = 25
ROOM_HISTORY_LIMIT = 25
DEFAULT_ROOM_LIMIT = 3
INVITE_LIFETIME = 48 * 3600
RESET_LIFETIME = 3600
ACCOUNT_SESSION_LIFETIME = 7 * 86400
STATIC = {'/': 'index.html', '/admin': 'index.html', '/app.js': 'app.js',
          '/account': 'index.html',
          '/files.js': 'files.js', '/ui.js': 'ui.js', '/style.css': 'style.css',
          '/room-search.js': 'room-search.js',
          '/asset-view.js': 'asset-view.js', '/pdf-preview.js': 'pdf-preview.js',
          '/markdown.mjs': 'markdown.mjs', '/vendor/markdown-it.mjs': 'vendor/markdown-it.mjs',
          '/vendor/pdfjs/pdf.min.mjs': 'vendor/pdfjs/pdf.min.mjs',
          '/vendor/pdfjs/pdf.worker.min.mjs': 'vendor/pdfjs/pdf.worker.min.mjs',
          '/vendor/fonts/FiraCode-Regular.woff2': 'vendor/fonts/FiraCode-Regular.woff2'}
MIME = {'.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript',
        '.css': 'text/css', '.woff2': 'font/woff2'}


def load_web(directory):
    # One revision for the whole module graph, including lazy imports and workers.
    files = {name: (directory / name).read_bytes() for name in sorted(set(STATIC.values()))}
    digest = hashlib.sha256()
    for name, body in files.items():
        digest.update(name.encode() + b'\0' + hashlib.sha256(body).digest())
    prefix = '/static/' + digest.hexdigest()[:20]
    files['index.html'] = files['index.html'].replace(b'/static/', prefix.encode() + b'/')
    responses = {}
    for name, body in files.items():
        mime = MIME[Path(name).suffix]
        compressed = None
        if mime.startswith('text/'):
            mime += '; charset=utf-8'
            compressed = gzip.compress(body, compresslevel=6, mtime=0)
        responses[name] = mime, body, compressed
    return prefix, responses


STATIC_PREFIX, WEB_FILES = load_web(ROOT / 'web')
VERSIONED_FILES = {STATIC_PREFIX + path: name for path, name in STATIC.items() if name != 'index.html'}
ROOM_CONTENT = re.compile(r'/api/room/[0-9]{6}/(?:messages|catalog|assets/\d+/\d+/(?:preview|changes|edit))')


def encode_response(req, body, compressed=None):
    req.headers.append(('Vary', 'Accept-Encoding'))
    for option in req.env.get('HTTP_ACCEPT_ENCODING', '').lower().split(','):
        match = re.fullmatch(r'gzip(?:\s*;\s*q\s*=\s*(\d(?:\.\d{0,3})?))?', option.strip())
        if match and 0 < float(match[1] or 1) <= 1:
            req.headers.append(('Content-Encoding', 'gzip'))
            return compressed if compressed is not None else gzip.compress(body, compresslevel=3, mtime=0)
    return body


def rows(cursor):
    return [dict(row) for row in cursor]


def field(data, key, limit):
    value = data.get(key)
    require(isinstance(value,str) and value.strip() and len(value) <= limit, 400, 'Check the information you entered.')
    return value.strip()


def retention(data):
    hours = data.get('hours',24)
    require(type(hours) is int and 1 <= hours <= 8760, 400, 'Choose a retention period between 1 and 8,760 hours.')
    return hours


def scheduled_close(data, now):
    deadline = data.get('close_at')
    require(deadline is None or type(deadline) is int and now < deadline <= MAX_CLOSE_AT,
            400, 'Choose a closing date and time in the future.')
    return deadline


def fold_text(value):
    return unicodedata.normalize('NFC', value or '').casefold()


def message_id(value):
    require(re.fullmatch(r'[0-9]{1,19}', value) and int(value) <= LAST_MESSAGE,
            400, 'Invalid message position.')
    return int(value)


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def username(data):
    value = field(data, 'username', 32).lower()
    require(re.fullmatch(r'[a-z0-9][a-z0-9_.-]{2,31}', value), 400,
            'Use 3 to 32 letters, digits, dots, underscores or hyphens for the username.')
    return value


def room_limit(data):
    value = data.get('room_limit', DEFAULT_ROOM_LIMIT)
    require(type(value) is int and 0 <= value <= 100, 400, 'Choose a room limit between 0 and 100.')
    return value


class Request:
    def __init__(self, env):
        self.env = env
        self.path = env['PATH_INFO']
        self.method = env['REQUEST_METHOD']
        self.query = parse_qs(env['QUERY_STRING'])
        self.stream = env['wsgi.input']
        self.length = int(env.get('CONTENT_LENGTH') or 0)
        self.cookies = SimpleCookie()
        self.cookies.load(env.get('HTTP_COOKIE',''))
        self.headers = []
        self.cache_control = 'no-store'

    def cookie(self, key):
        item = self.cookies.get(key)
        return token_hash(item.value if item else '')

    def body(self, limit=300000):
        require(0 < self.length <= limit, 413, 'Invalid request size.')
        value = json.loads(self.stream.read(self.length))
        require(isinstance(value,dict), 400, 'Invalid request data.')
        return value

    def arg(self, key, default=''):
        return self.query.get(key, [default])[0]


class App:
    def __init__(self, directory, password, origin, sweep=True, trusted_proxy='', tex_socket=''):
        require(12 <= len(password) <= 1024, 500, 'Set ADMIN_PASSWORD to between 12 and 1,024 characters.')
        self.password = token_hash(password)
        self.origin = origin.rstrip('/')
        self.trusted_proxy = ipaddress.ip_network(trusted_proxy, strict=False) if trusted_proxy else None
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.database = str(Path(directory) / 'rooms.sqlite3')
        self.limits = {}
        self.limit_prune_at = 0
        self.limit_lock = threading.Lock()
        self.uploads = threading.BoundedSemaphore(3)
        self.searches = threading.BoundedSemaphore(2)
        self.tex_socket = tex_socket
        self.tex_job = threading.BoundedSemaphore()
        self.password_checks = threading.BoundedSemaphore(2)
        with closing(self.connect()) as db:
            db.executescript((ROOT/'schema.sql').read_text())
            with db:
                db.execute('BEGIN IMMEDIATE')
                migrate_uploaders = False
                for table, name, declaration in (
                    ('rooms', 'close_at', 'INTEGER'),
                    ('rooms', 'history_id', 'TEXT'),
                    ('rooms', 'upload_revision', 'INTEGER NOT NULL DEFAULT 0'),
                    ('rooms', 'catalog_revision', 'INTEGER NOT NULL DEFAULT 0'),
                    ('rooms', 'owner', 'INTEGER REFERENCES accounts ON DELETE SET NULL'),
                    ('accounts', 'disabled', 'INTEGER NOT NULL DEFAULT 0'),
                    ('assets', 'deleted_revision', 'INTEGER NOT NULL DEFAULT 0'),
                    ('messages', 'sender', 'TEXT'),
                    ('messages', 'attachments', 'TEXT'),
                    ('versions', 'lang', "TEXT NOT NULL DEFAULT ''"),
                    ('versions', 'uploader', 'TEXT'),
                    ('versions', 'hidden', 'INTEGER NOT NULL DEFAULT 0'),
                    ('versions', 'visibility_revision', 'INTEGER NOT NULL DEFAULT 0'),
                    ('versions', 'kind', 'TEXT'),
                ):
                    columns = {column['name'] for column in db.execute(f'PRAGMA table_info({table})')}
                    if name not in columns:
                        db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')
                        migrate_uploaders |= name == 'uploader'
                db.execute('UPDATE rooms SET history_id=lower(hex(randomblob(16))) WHERE history_id IS NULL')
                db.execute('CREATE UNIQUE INDEX IF NOT EXISTS room_history ON rooms(history_id)')
                db.execute('CREATE INDEX IF NOT EXISTS room_owner ON rooms(owner,expires)')
                db.execute('UPDATE versions SET kind=(SELECT a.kind FROM assets a WHERE a.id=versions.asset) WHERE kind IS NULL')
                assets.migrate_snippets(db)
                if migrate_uploaders:
                    assets.migrate_uploaders(db)
                if db.execute('PRAGMA user_version').fetchone()[0] < 1:
                    room_links.backfill(db)
                    db.execute('PRAGMA user_version=1')
        if sweep:
            threading.Thread(target=self.sweeper,daemon=True).start()

    def connect(self):
        db = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        db.create_function('fold_text', 1, fold_text, deterministic=True)
        return db

    def clean(self, db, now):
        db.execute('DELETE FROM rooms WHERE expires<=?', (now,))
        db.execute('DELETE FROM admins WHERE expires<=?', (now,))
        db.execute('DELETE FROM account_sessions WHERE expires<=?', (now,))

    def sweeper(self):
        while True:
            try:
                with closing(self.connect()) as db:
                    self.clean(db, int(time.time()))
            except sqlite3.Error:
                traceback.print_exc()
            time.sleep(30)

    def throttle(self, req, action, limit):
        now = time.monotonic()
        identity = req.env.get('REMOTE_ADDR','')
        if self.trusted_proxy and identity:
            try:
                if ipaddress.ip_address(identity) in self.trusted_proxy:
                    identity = str(ipaddress.ip_address(req.env.get('HTTP_X_REAL_IP', '')))
            except ValueError:
                pass
        key = (action,identity)
        with self.limit_lock:
            if len(self.limits) > 512 and now >= self.limit_prune_at:
                self.limits = {k:q for k,q in self.limits.items() if q and q[-1]>now-60}
                self.limit_prune_at = now + 5
            require(key in self.limits or len(self.limits) < 4096, 429, 'Too many requests. Try again shortly.')
            q = self.limits.setdefault(key, deque())
            while q and q[0] <= now-60:
                q.popleft()
            require(len(q)<limit, 429, 'Too many attempts. Try again in a minute.')
            q.append(now)

    def set_cookie(self, req, name, value, path, age=None):
        flags = f'{name}={value}; HttpOnly; SameSite=Strict; Path={path}'
        if self.origin.startswith('https://'):
            flags += '; Secure'
        if age is not None:
            flags += f'; Max-Age={age}'
        req.headers.append(('Set-Cookie',flags))

    def __call__(self, env, start_response):
        status, extra = 200, []
        cache_control = 'no-store'
        try:
            req = Request(env)
            result = self.dispatch(req)
            extra = req.headers
            if isinstance(result, tuple):
                mime, payload = result
            else:
                mime, payload = 'application/json; charset=utf-8', json.dumps(result, ensure_ascii=False).encode()
                if req.method == 'GET' and len(payload) >= 1024 and ROOM_CONTENT.fullmatch(req.path):
                    payload = encode_response(req, payload)
            cache_control = req.cache_control
        except (Problem, ValueError, UnicodeError, RecursionError) as err:
            status = err.status if isinstance(err, Problem) else 400
            message = str(err) if isinstance(err, Problem) else 'Invalid request data.'
            mime, payload = 'application/json', json.dumps({'error': message}).encode()
        except Exception:
            traceback.print_exc()
            status, mime, payload = 500, 'application/json', b'{"error":"Server error."}'
        headers = [('Content-Type',mime),('Cache-Control',cache_control),
                   ('Referrer-Policy','no-referrer'),('X-Content-Type-Options','nosniff'),
                   ('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")]
        if isinstance(payload,bytes):
            headers.append(('Content-Length',str(len(payload))))
            body = [payload]
        else:
            body = FileWrapper(payload,64*1024)
        start_response(f'{status} {HTTPStatus(status).phrase}', headers + extra)
        return body

    def dispatch(self, req):
        path, method = req.path, req.method
        if method == 'GET':
            name = STATIC.get(path) or VERSIONED_FILES.get(path)
            if re.fullmatch(r'/r/[0-9]{6}', path):
                name = 'index.html'
            if name:
                if path in VERSIONED_FILES:
                    req.cache_control = 'public, max-age=31536000, immutable'
                mime, body, compressed = WEB_FILES[name]
                if compressed is not None:
                    body = encode_response(req, body, compressed)
                return mime, body
        if path == '/api/health' and method == 'GET':
            with closing(self.connect()) as db:
                db.execute('SELECT code FROM rooms LIMIT 1').fetchone()
            return {'ok':True}
        if method != 'GET':
            require(req.env.get('HTTP_X_TEMPCHAT') == '1' and req.env.get('HTTP_ORIGIN', self.origin) == self.origin,
                    403, 'Request origin is not allowed.')
        now = int(time.time())
        with closing(self.connect()) as db, db:
            if path == '/api/recent-rooms' and method == 'POST':
                return self.recent_rooms(db, req, now)
            if path.startswith('/api/admin/'):
                return self.admin(db,req,now)
            if path.startswith('/api/account/'):
                return self.account(db, req, now)
            match = re.fullmatch(r'/api/room/([0-9]{6})/(.+)',path)
            require(match,404,'Not found.')
            room, action = match.groups()
            folder_upload = re.fullmatch(r'assets/(\d+)/(\d+)/files', action)
            replacement = re.fullmatch(r'assets/(\d+)/(\d+)/replace', action)
            if method == 'POST' and (action in ('assets', 'share') or folder_upload or replacement):
                self.member(db,req,room,now)
                require(self.uploads.acquire(blocking=False),503,'Other uploads are in progress. Try again shortly.')
                try:
                    shared = action == 'share'
                    packet = (assets.unpack_share if shared else assets.unpack)(req.stream, req.length)
                    db.execute('BEGIN IMMEDIATE')
                    saved_at = int(time.time())
                    member = self.member(db,req,room,saved_at)
                    if shared:
                        text, packets = packet
                        saved = assets.share(db, room, member, saved_at, text, packets)
                        room_links.remember(db, room, member['nick'], saved_at, text)
                        return saved
                    if folder_upload:
                        row, manifest = assets.snapshot(db, room, *folder_upload.groups())
                        return assets.update_folder(db, room, row, manifest, member, saved_at, packet)
                    if replacement:
                        row, _ = assets.snapshot(db, room, *replacement.groups())
                        return assets.replace_code(db, room, row, member, saved_at, packet)
                    return assets.save(db,room,member,saved_at,packet)
                finally:
                    self.uploads.release()
            compiling = method == 'POST' and action.endswith('/latex')
            writing = method != 'GET' and not compiling and action != 'share-conflicts'
            db.execute('BEGIN IMMEDIATE' if writing else 'BEGIN')
            if action == 'join' and method == 'POST':
                self.throttle(req,'join',45)
                info = self.room(db,room,now)
                nick = field(req.body(),'nick',40)
                token = secrets.token_urlsafe(32)
                db.execute('DELETE FROM members WHERE token=? AND room=?',(req.cookie('member'),room))
                db.execute('INSERT INTO members VALUES(?,?,?,?)',(token_hash(token),room,nick,now))
                self.touch(db,room,now)
                self.set_cookie(req,'member',token,f'/api/room/{room}/')
                return {'code':room, 'history_id':info['history_id']}
            member = self.member(db,req,room,now)
            nick = member['nick']
            if action == 'state' and method == 'GET':
                if now-member['seen']>=15:
                    # Most polls are reads. Only claim the writer for a presence heartbeat.
                    db.commit()
                    db.execute('BEGIN IMMEDIATE')
                    now = int(time.time())
                    member = self.member(db, req, room, now)
                    db.execute('UPDATE members SET seen=? WHERE token=?',(now,member['token']))
                    self.touch(db,room,now)
                info = self.room(db,room,now)
                people = [r[0] for r in db.execute('SELECT nick FROM members WHERE room=? AND seen>? ORDER BY nick',(room,now-PRESENCE))]
                return {'room':{key: info[key] for key in info.keys() if key != 'owner'},'nick':member['nick'],'people':people,
                        'last':db.execute('SELECT coalesce(max(id),0) FROM messages WHERE room=?',(room,)).fetchone()[0]}
            if action == 'leave' and method == 'POST':
                db.execute('DELETE FROM members WHERE token=?',(member['token'],))
                if not db.execute('SELECT 1 FROM members WHERE room=? AND seen>?',(room, now-PRESENCE)).fetchone():
                    db.execute('UPDATE rooms SET expires=?+hours*3600 WHERE code=? AND close_at IS NULL',(now,room))
                self.set_cookie(req,'member','',f'/api/room/{room}/',0)
                return {'ok':True}
            if action == 'messages':
                if method == 'POST':
                    data = req.body()
                    kind = data.get('kind')
                    require(kind in ('text','code'),400,'Choose a message type.')
                    body = data.get('body')
                    require(isinstance(body,str) and body.strip() and len(body)<=64000,400,'A message must be between 1 and 64,000 characters.')
                    lang = data.get('lang','')
                    require(isinstance(lang,str) and len(lang)<=40,400,'Invalid language.')
                    if kind == 'code':
                        return assets.save_snippet(db, room, member, now, body, lang, data)
                    db.execute("INSERT INTO messages(room,kind,author,body,lang,created,sender) VALUES(?,?,?,?,?,?,?)",
                               (room,kind,nick,body,'',now,member['token']))
                    room_links.remember(db, room, nick, now, body)
                    return {'ok':True}
                if method == 'GET':
                    return self.messages(db,req,room,member['token'])
            if action == 'catalog' and method == 'GET':
                items = assets.catalog(db, room)
                return {'files': [item for item in items if item['kind'] != 'code'],
                        'codes': [item for item in items if item['kind'] == 'code'],
                        'links': room_links.catalog(db, room)}
            if action == 'share-conflicts' and method == 'POST':
                return assets.share_conflicts(db, room, req.body(32768).get('items'))
            if action == 'upload-visibility' and method == 'GET':
                return assets.changed_uploads(db, room, message_id(req.arg('after', '0')))
            if action == 'hidden-uploads' or action.endswith(('/visibility', '/delete')):
                return self.moderate_uploads(db, req, room, action, now, member['token'], nick)
            if action in ('search', 'message-search', 'room-search') and method == 'GET':
                require(self.searches.acquire(blocking=False), 503, 'Other searches are running. Try again shortly.')
                try:
                    if action == 'message-search':
                        return self.search_messages(db, req, room)
                    query = req.arg('q').strip()
                    if action == 'room-search':
                        return {'messages': self.search_messages(db, req, room, page_size=6),
                                'assets': assets.search_paths(db, room, query, 'all', 0, page_size=6,
                                                              links=room_links.catalog(db, room))}
                    category = req.arg('category', 'all')
                    offset = req.arg('offset', '0')
                    require(0 < len(query) <= 1024 and category in ('all', 'files', 'codes', 'links') and
                            re.fullmatch(r'[0-9]{1,9}', offset), 400, 'Invalid search.')
                    return assets.search_paths(db, room, query, category, int(offset),
                                               links=room_links.catalog(db, room) if category in ('all', 'links') else ())
                finally:
                    self.searches.release()
            code = re.fullmatch(r'code/(\d+)',action)
            if code and method == 'GET':
                row = db.execute("SELECT id,author,body,lang,created,asset,num FROM messages "
                                 "WHERE room=? AND kind='code' AND id=?", (room,code[1])).fetchone()
                require(row,404,'Code snippet not found.')
                return dict(row)
            return self.asset_action(db,req,room,member,now,action)

    @staticmethod
    def recent_rooms(db, req, now):
        # Only a prior join or an existing room session provides the unguessable room identifier.
        ids = req.body(limit=2048).get('history_ids')
        require(isinstance(ids, list) and len(ids) <= ROOM_HISTORY_LIMIT and
                all(isinstance(item, str) and re.fullmatch(r'[0-9a-f]{32}', item) for item in ids),
                400, 'Invalid recent room history.')
        if not ids:
            return {'rooms': []}
        placeholders = ','.join('?' for _ in ids)
        rooms = rows(db.execute('SELECT history_id,code,title FROM rooms WHERE expires>? '
                                f'AND history_id IN ({placeholders})', (now, *ids)))
        return {'rooms': rooms}

    @staticmethod
    def room(db,room,now):
        item = db.execute('SELECT * FROM rooms WHERE code=? AND expires>?',(room,now)).fetchone()
        require(item,404,'Room not found. Check the code or ask the host if the room is still open.')
        return item

    def member(self,db,req,room,now):
        self.room(db,room,now)
        row = db.execute('SELECT * FROM members WHERE room=? AND token=?',(room,req.cookie('member'))).fetchone()
        require(row,401,'Enter a nickname to join the room.')
        return row

    @staticmethod
    def touch(db,room,now):
        db.execute('UPDATE rooms SET expires=?+hours*3600 WHERE code=? AND close_at IS NULL',(now+PRESENCE,room))

    @staticmethod
    def moderate_uploads(db, req, room, action, now, actor=None, author='Admin'):
        if action == 'hidden-uploads' and req.method == 'GET':
            return assets.hidden_uploads(db, room, actor)
        match = re.fullmatch(r'assets/([1-9][0-9]{0,18})/([1-9][0-9]{0,18})/(visibility|delete)', action)
        require(match, 404, 'Upload action not found.')
        asset, num = message_id(match[1]), message_id(match[2])
        if match[3] == 'delete' and req.method == 'DELETE':
            return assets.delete_file(db, room, asset, num, req.arg('path'), actor, author, now)
        require(match[3] == 'visibility' and req.method == 'POST', 404, 'Upload action not found.')
        hidden = req.body(128).get('hidden')
        require(type(hidden) is bool, 400, 'Choose whether to hide this upload.')
        return assets.upload_visibility(db, room, asset, num, hidden, actor)

    def account_password(self, value, salt):
        require(self.password_checks.acquire(blocking=False), 503, 'Sign-in is busy. Try again shortly.')
        try:
            return hashlib.scrypt(value.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2)
        finally:
            self.password_checks.release()

    def start_account_session(self, db, req, account, now):
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM account_sessions WHERE token=?', (req.cookie('account'),))
        db.execute('INSERT INTO account_sessions VALUES(?,?,?)',
                   (token_hash(token), account, now + ACCOUNT_SESSION_LIFETIME))
        self.set_cookie(req, 'account', token, '/api/account/', ACCOUNT_SESSION_LIFETIME)
        return {'ok': True}

    def redeem_account_link(self, db, req, now, action, data, password):
        reset = action == 'reset-password'
        name = 'reset' if reset else 'invite'
        token = data.get(name)
        require(isinstance(token, str) and re.fullmatch(r'[A-Za-z0-9_-]{43}', token),
                400, 'Invalid password reset link.' if reset else 'Invalid invitation link.')
        if reset:
            require(password == data.get('confirm_password'), 400, 'The passwords must match.')
        digest = token_hash(token)
        condition = 'password_hash IS NOT NULL' if reset else 'password_hash IS NULL'
        match = f'invite_hash=? AND invite_expires>? AND disabled=0 AND {condition}'
        error = ('This password reset link has expired or already been used.' if reset
                 else 'This invitation has expired or already been used.')
        pending = db.execute(f'SELECT id FROM accounts WHERE {match}', (digest, now)).fetchone()
        require(pending, 404, error)
        salt = secrets.token_bytes(16)
        password_hash = self.account_password(password, salt)
        db.execute('BEGIN IMMEDIATE')
        claimed = db.execute('UPDATE accounts SET password_hash=?,salt=?,invite_hash=NULL,invite_expires=NULL '
                             f'WHERE id=? AND {match}',
                             (password_hash, salt, pending['id'], digest, int(time.time())))
        require(claimed.rowcount == 1, 404, error)
        if reset:
            db.execute('DELETE FROM account_sessions WHERE account=?', (pending['id'],))
            return {'ok': True}
        return self.start_account_session(db, req, pending['id'], now)

    def account(self, db, req, now):
        action = req.path.removeprefix('/api/account/')
        if action in ('login', 'claim', 'reset-password') and req.method == 'POST':
            self.throttle(req, 'account-auth', 10)
            data = req.body(8192)
            password = data.get('password')
            require(isinstance(password, str) and 12 <= len(password) <= 1024, 400,
                    'Enter a password between 12 and 1,024 characters.')
            if action != 'login':
                return self.redeem_account_link(db, req, now, action, data, password)
            name = username(data)
            account = db.execute('SELECT id,password_hash,salt FROM accounts WHERE username=?',
                                 (name,)).fetchone()
            salt = account['salt'] if account and account['salt'] else bytes(16)
            expected = account['password_hash'] if account and account['password_hash'] else bytes(64)
            valid = hmac.compare_digest(self.account_password(password, salt), expected)
            require(valid and account and account['password_hash'], 401, 'Incorrect username or password.')
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT 1 FROM accounts WHERE id=? AND username=? AND password_hash=? '
                                 'AND salt=? AND disabled=0', (account['id'], name, expected, salt)).fetchone()
            require(current, 401, 'Incorrect username or password.')
            return self.start_account_session(db, req, account['id'], now)
        db.execute('BEGIN' if req.method == 'GET' else 'BEGIN IMMEDIATE')
        account = db.execute('SELECT a.id,a.username,a.room_limit FROM accounts a JOIN account_sessions s '
                             'ON s.account=a.id WHERE s.token=? AND s.expires>? AND a.disabled=0',
                             (req.cookie('account'), now)).fetchone()
        require(account, 401, 'Log in to your account.')
        if action == 'logout' and req.method == 'POST':
            db.execute('DELETE FROM account_sessions WHERE token=?', (req.cookie('account'),))
            self.set_cookie(req, 'account', '', '/api/account/', 0)
            return {'ok': True}
        if action == 'rooms' and req.method == 'GET':
            return {**dict(account), 'rooms': self.list_rooms(db, now, account['id'])}
        return self.manage_rooms(db, req, now, action, account)

    @staticmethod
    def new_account_link(db, account_id, now, reset=False):
        token = secrets.token_urlsafe(32)
        expires = now + (RESET_LIFETIME if reset else INVITE_LIFETIME)
        condition = 'password_hash IS NOT NULL' if reset else 'password_hash IS NULL'
        updated = db.execute('UPDATE accounts SET invite_hash=?,invite_expires=? '
                             f'WHERE id=? AND disabled=0 AND {condition}', (token_hash(token), expires, account_id))
        require(updated.rowcount == 1, 404, 'Active account not found.' if reset else 'Pending account not found.')
        return {'reset' if reset else 'invite': token, 'expires': expires}

    def manage_accounts(self, db, req, now, action):
        if action == 'users' and req.method == 'GET':
            return rows(db.execute(
                'SELECT a.id,a.username,a.room_limit,a.invite_expires,a.disabled,a.password_hash IS NOT NULL AS active,'
                '(SELECT count(*) FROM rooms r WHERE r.owner=a.id AND r.expires>?) AS rooms '
                'FROM accounts a ORDER BY username', (now,)))
        if action == 'users' and req.method == 'POST':
            data = req.body(8192)
            name, limit = username(data), room_limit(data)
            require(not db.execute('SELECT 1 FROM accounts WHERE username=?', (name,)).fetchone(),
                    409, 'This username already exists.')
            # Keep account URLs stable after deletion and stay within the browser's safe integer range.
            while True:
                account = 2**52 + secrets.randbits(52)
                if not db.execute('SELECT 1 FROM accounts WHERE id=?', (account,)).fetchone():
                    break
            db.execute('INSERT INTO accounts(id,username,room_limit) VALUES(?,?,?)', (account, name, limit))
            return {'id': account, 'username': name, **self.new_account_link(db, account, now)}
        match = re.fullmatch(r'users/([1-9][0-9]{0,18})(?:/(invite|reset-password))?', action)
        require(match, 404, 'Account not found.')
        account = message_id(match[1])
        if match[2] and req.method == 'POST':
            return self.new_account_link(db, account, now, reset=match[2] == 'reset-password')
        if not match[2] and req.method == 'PATCH':
            return self.update_account(db, account, req.body(1024))
        if not match[2] and req.method == 'DELETE':
            removed = db.execute('DELETE FROM accounts WHERE id=?', (account,))
            require(removed.rowcount == 1, 404, 'Account not found.')
            return {'ok': True}
        raise Problem(404, 'Account action not found.')

    @staticmethod
    def update_account(db, account, data):
        existing = db.execute('SELECT username,room_limit,disabled FROM accounts WHERE id=?', (account,)).fetchone()
        require(existing, 404, 'Account not found.')
        require(data and data.keys() <= {'username', 'room_limit', 'disabled'}, 400, 'Invalid account settings.')
        name = username(data) if 'username' in data else existing['username']
        limit = room_limit(data) if 'room_limit' in data else existing['room_limit']
        disabled = data.get('disabled', bool(existing['disabled']))
        require(type(disabled) is bool, 400, 'Choose whether to suspend the account.')
        require(not db.execute('SELECT 1 FROM accounts WHERE username=? AND id<>?', (name, account)).fetchone(),
                409, 'This username already exists.')
        db.execute('UPDATE accounts SET username=?,room_limit=?,disabled=? WHERE id=?', (name, limit, disabled, account))
        if disabled:
            db.execute('UPDATE accounts SET invite_hash=NULL,invite_expires=NULL WHERE id=?', (account,))
            db.execute('DELETE FROM account_sessions WHERE account=?', (account,))
        return {'ok': True}

    @staticmethod
    def messages(db,req,room,token):
        query = ('SELECT m.id,m.room,m.kind,m.author,m.body,m.lang,m.asset,m.num,m.created,m.attachments,a.name,v.kind AS asset_kind,'
                 'coalesce(a.deleted_revision,0) AS deleted_revision,'
                 'coalesce(m.sender=?,0) AS mine,coalesce(v.hidden,0) AS upload_hidden FROM messages m '
                 'LEFT JOIN assets a ON a.id=m.asset LEFT JOIN versions v ON v.asset=m.asset AND v.num=m.num WHERE m.room=?')
        around = req.arg('around')
        if around:
            target = message_id(around)
            nearby = rows(db.execute(query+' AND m.id<=? ORDER BY m.id DESC LIMIT 5', (token, room, target)))
            require(nearby and nearby[0]['id'] == target, 404, 'Message not found.')
            batch = nearby[::-1] + rows(db.execute(query+' AND m.id>? ORDER BY m.id LIMIT 4', (token, room, target)))
        elif req.arg('after'):
            batch = rows(db.execute(query+' AND m.id>? ORDER BY m.id LIMIT 80', (token, room, message_id(req.arg('after')))))
        else:
            before = message_id(req.arg('before', str(LAST_MESSAGE)))
            batch = rows(db.execute(query+' AND m.id<? ORDER BY m.id DESC LIMIT 80', (token, room, before)))[::-1]
        for item in batch:
            if attachments := item.pop('attachments'):
                item['attachments'] = App.chat_attachments(db, attachments)
            deleted = bool(item.pop('deleted_revision'))
            if item.pop('upload_hidden') or deleted:
                item['name'] = None
                item['attachments'] = [{'asset': item['asset'], 'num': item['num'],
                                        'deleted' if deleted else 'hidden': True}]
        return batch

    @staticmethod
    def chat_attachments(db, packed):
        items = json.loads(packed) if packed else []
        for index, item in enumerate(items):
            row = db.execute('SELECT a.deleted_revision, v.hidden FROM assets a '
                             'LEFT JOIN versions v ON v.asset=a.id AND v.num=? WHERE a.id=?',
                             (item['num'], item['asset'])).fetchone()
            if row and row['deleted_revision']:
                items[index] = {'asset': item['asset'], 'num': item['num'], 'deleted': True}
            elif row and row['hidden']:
                items[index] = {'asset': item['asset'], 'num': item['num'], 'hidden': True}
        return items

    @staticmethod
    def search_messages(db, req, room, page_size=CHAT_SEARCH_PAGE):
        query = req.arg('q').strip()
        require(0 < len(query) <= 1024, 400, 'Enter between 1 and 1,024 characters to search.')
        term = fold_text(query)
        before = message_id(req.arg('before', str(LAST_MESSAGE)))
        hits = rows(db.execute(
            'SELECT m.id,m.author,m.created,m.body,a.name,m.attachments FROM messages m '
            'LEFT JOIN versions v ON v.asset=m.asset AND v.num=m.num '
            'LEFT JOIN assets a ON a.id=m.asset AND a.deleted_revision=0 AND coalesce(v.hidden,0)=0 WHERE m.room=? AND m.id<? AND ('
            'instr(fold_text(m.body),?)>0 OR instr(fold_text(m.author),?)>0 OR instr(fold_text(a.name),?)>0 OR '
            "EXISTS (SELECT 1 FROM json_each(m.attachments) item JOIN versions av "
            "ON av.asset=json_extract(item.value,'$.asset') AND av.num=json_extract(item.value,'$.num') AND av.hidden=0 "
            "WHERE instr(fold_text(json_extract(item.value,'$.name')),?)>0)) ORDER BY m.id DESC LIMIT ?",
            (room, before, term, term, term, term, page_size + 1)))
        page = hits[:page_size]
        for hit in page:
            body = ' '.join(hit.pop('body').split())
            names = [item['name'] for item in App.chat_attachments(db, hit.pop('attachments')) if 'name' in item]
            if name := hit.pop('name'):
                names.append(name)
            match = fold_text(body).find(term)
            start = min(max(0, match - 60), max(0, len(body) - 180))
            end = start + 180
            hit['excerpt'] = ('…' if start else '') + body[start:end] + ('…' if len(body) > end else '')
            hit['files'] = ' · '.join(names)[:220]
        return {'items': page, 'next': page[-1]['id'] if len(hits) > page_size else None}

    def admin(self,db,req,now):
        action = req.path.removeprefix('/api/admin/')
        method = req.method
        db.execute('BEGIN IMMEDIATE' if method != 'GET' else 'BEGIN')
        if action == 'login' and method == 'POST':
            self.throttle(req,'admin',8)
            password = req.body().get('password')
            require(isinstance(password, str) and len(password) <= 1024 and
                    hmac.compare_digest(self.password, token_hash(password)), 401, 'Incorrect admin password.')
            token = secrets.token_urlsafe(32)
            db.execute('DELETE FROM admins WHERE token=?', (req.cookie('admin'),))
            db.execute('INSERT INTO admins VALUES(?,?)',(token_hash(token),now+43200))
            self.set_cookie(req,'admin',token,'/api/admin/',43200)
            return {'ok':True}
        require(db.execute('SELECT 1 FROM admins WHERE token=? AND expires>?',(req.cookie('admin'),now)).fetchone(),401,'Log in to the admin panel.')
        if action == 'logout' and method == 'POST':
            db.execute('DELETE FROM admins WHERE token=?',(req.cookie('admin'),))
            self.set_cookie(req,'admin','','/api/admin/',0)
            return {'ok':True}
        if action == 'users' or action.startswith('users/'):
            return self.manage_accounts(db, req, now, action)
        return self.manage_rooms(db, req, now, action)

    @staticmethod
    def list_rooms(db, now, owner=None):
        return rows(db.execute('SELECT r.*,(SELECT count(*) FROM members WHERE room=r.code AND seen>?) AS online '
                               'FROM rooms r WHERE expires>? AND (? IS NULL OR r.owner=?) ORDER BY created DESC,code',
                               (now - PRESENCE, now, owner, owner)))

    def manage_rooms(self, db, req, now, action, account=None):
        method = req.method
        owner = account['id'] if account else None
        moderation = re.fullmatch(r'rooms/([0-9]{6})/(hidden-uploads|assets/[0-9]+/[0-9]+/(?:visibility|delete))', action)
        if moderation:
            room = self.room(db, moderation[1], now)
            require(owner is None or room['owner'] == owner, 404, 'Room not found.')
            return self.moderate_uploads(db, req, moderation[1], moderation[2], now,
                                         author=account['username'] if account else 'Admin')
        if action == 'rooms' and method == 'GET':
            return self.list_rooms(db, now)
        if action == 'rooms' and method == 'POST':
            if owner is not None:
                used = db.execute('SELECT count(*) FROM rooms WHERE owner=? AND expires>?', (owner, now)).fetchone()[0]
                require(used < account['room_limit'], 409, 'You have reached your active room limit.')
            data = req.body()
            name, hours = field(data,'title',80), retention(data)
            close_at = scheduled_close(data, now)
            while True:
                code = f'{secrets.randbelow(1000000):06}'
                if not db.execute('SELECT 1 FROM rooms WHERE code=?',(code,)).fetchone():
                    break
            db.execute('INSERT INTO rooms(code,title,hours,created,expires,close_at,history_id,owner) VALUES(?,?,?,?,?,?,?,?)',
                       (code, name, hours, now, close_at if close_at is not None else now + hours * 3600,
                        close_at, secrets.token_hex(16), owner))
            return {'code':code}
        match = re.fullmatch(r'rooms/(\d{6})',action)
        if match:
            room = self.room(db,match[1],now)
            require(owner is None or room['owner'] == owner, 404, 'Room not found.')
            if method == 'GET':
                return dict(room)
            if method == 'PATCH':
                data = req.body()
                require(any(key in data for key in ('title', 'hours', 'close_at')), 400,
                        'Provide a room name or auto-close setting.')
                title = field(data, 'title', 80) if 'title' in data else room['title']
                hours = retention(data) if 'hours' in data else room['hours']
                close_at = scheduled_close(data, now) if 'close_at' in data else room['close_at']
                if close_at is not None:
                    expires = close_at
                elif room['close_at'] is not None:
                    occupied = db.execute('SELECT 1 FROM members WHERE room=? AND seen>?',
                                          (room['code'], now - PRESENCE)).fetchone()
                    expires = now + hours * 3600 + (PRESENCE if occupied else 0)
                else:
                    expires = room['expires'] + 3600 * (hours - room['hours'])
                db.execute('UPDATE rooms SET title=?,hours=?,expires=?,close_at=? WHERE code=?',
                           (title, hours, expires, close_at, room['code']))
                return {'ok': True, 'room': {**dict(room), 'title': title, 'hours': hours, 'expires': expires,
                                             'close_at': close_at}}
            if method == 'DELETE':
                db.execute('DELETE FROM rooms WHERE code=?',(room['code'],))
                return {'ok':True}
        raise Problem(404,'Not found.')

    def asset_action(self,db,req,room,member,now,action):
        match = re.fullmatch(r'assets/(\d+)(?:/(\d+)/(download|preview|changes|restore|latex|edit|rename))?',action)
        require(match,404,'Asset not found.')
        asset, num, op = match.groups()
        if not op and req.method == 'GET':
            obj = db.execute('SELECT id,room,name,kind FROM assets WHERE id=? AND room=? AND deleted_revision=0',
                             (asset,room)).fetchone()
            require(obj,404,'Asset not found.')
            history = rows(db.execute("SELECT num,author,created,note,size,lang,kind,coalesce(uploader=?,0) AS mine, "
                                      "CASE WHEN kind='file' THEN (SELECT key FROM json_each(manifest) LIMIT 1) END AS filename "
                                      'FROM versions WHERE asset=? AND hidden=0 ORDER BY num DESC', (member['token'], asset)))
            require(history, 404, 'Asset not found.')
            uploader = db.execute('SELECT uploader FROM versions WHERE asset=? ORDER BY num LIMIT 1', (asset,)).fetchone()[0]
            return {**dict(obj), 'kind': history[0]['kind'], 'history': history,
                    'can_delete': uploader == member['token']}
        row, manifest = assets.snapshot(db,room,asset,num)
        path = req.arg('path')
        if op == 'latex':
            require(req.method == 'POST', 405, 'Method not allowed.')
            return self.render_latex(db, req, room, row, manifest, path)
        if op == 'rename':
            require(req.method == 'POST', 405, 'Method not allowed.')
            return assets.rename(db, room, row, manifest, path, member, now, req.body(8192).get('name'))
        if op == 'edit':
            path = path or (next(iter(manifest)) if row['kind'] != 'folder' else '')
            require(manifest.get(path), 404, 'File not found.')
            require(not path.lower().endswith('.pdf'), 422, 'PDF files cannot be edited as text.')
            if req.method == 'POST':
                data = req.body(6 * assets.EDIT_LIMIT + 4096)
                return assets.edit_text(db, room, row, manifest, path, member, now,
                                        data.get('text'), data.get('note', ''), data.get('lang', row['lang']))
            require(req.method == 'GET', 405, 'Method not allowed.')
            text = assets.editable_text(db, room, manifest[path])
            require(text is not None, 422, 'Only UTF-8 text files up to 256 KiB can be edited.')
            return {'text': text, 'lang': row['lang']} if row['kind'] == 'code' else {'text': text}
        if op == 'restore' and req.method == 'POST':
            snippet = None
            if row['kind'] == 'code':
                snippet = assets.get_blob(db, room, manifest[assets.CODE_PATH]).decode()
            return assets.revision(db, room, asset, member, now, f'Restored v{num}', manifest,
                                   row['size'], row['kind'], snippet, row['lang'])
        require(req.method == 'GET' and op != 'restore',405,'Method not allowed.')
        if op == 'changes':
            base = req.arg('from') or str(db.execute(
                'SELECT coalesce(max(num),0) FROM versions WHERE asset=? AND num<? AND hidden=0', (asset, num)).fetchone()[0])
            require(re.fullmatch(r'[0-9]{1,19}', base) and int(base) < int(num),
                    400, 'Choose an earlier version to compare.')
            old = assets.snapshot(db, room, asset, int(base))[1] if int(base) else {}
            if row['kind'] != 'folder':
                entry = next(iter(manifest))
                if path == entry and old:
                    old = {entry: next(iter(old.values()))}
            if path:
                if req.arg('format') == 'split':
                    return assets.diff_blocks(db, room, old, manifest, path)
                return {'text':assets.diff_text(db,room,old,manifest,path)}
            return assets.changes(old, manifest, details=req.arg('format') == 'split')
        if op == 'preview' and not path and row['kind']=='folder':
            return {'type':'folder','entries':[{'path':p,'dir':v is None} for p,v in sorted(manifest.items())]}
        if not path and row['kind'] != 'folder':
            path = next(iter(manifest))
        mime = 'application/octet-stream'
        if path:
            require(manifest.get(path),404,'File not found.')
            if op == 'preview':
                if row['kind'] == 'code':
                    preview = {'type': 'text', 'text': assets.get_blob(db, room, manifest[path]).decode(),
                               'lang': row['lang'], 'editable': True}
                else:
                    preview = assets.preview(db, room, manifest[path], path)
                    if preview['type'] == 'text' or (
                        preview['type'] == 'table' and assets.editable_text(db, room, manifest[path]) is not None
                    ):
                        preview['editable'] = True
                if self.is_latex(row, path):
                    if self.tex_socket:
                        preview['latex'] = True
                    if row['kind'] == 'folder':
                        pdf_path = assets.companion_path(manifest, path, '.pdf')
                        if pdf_path and assets.is_pdf(db, room, manifest[pdf_path]):
                            preview['pdf_path'] = pdf_path
                if row['kind'] == 'folder' and preview['type'] == 'pdf':
                    tex_path = assets.companion_path(manifest, path, '.tex')
                    if tex_path:
                        preview['tex_path'] = tex_path
                return preview
            payload = assets.get_blob(db,room,manifest[path])
            if row['kind'] == 'code':
                suffix = '.tex' if row['lang'] in ('tex', 'latex') else '.txt'
                filename = row['name']
                if suffix == '.txt' or not filename.lower().endswith(suffix):
                    filename += suffix
            else:
                filename = path.split('/')[-1]
                if filename.lower().endswith('.pdf') and assets.has_pdf_header(payload):
                    mime = 'application/pdf'
        else:
            payload = assets.archive(db,room,row['name'],manifest)
            filename = row['name']+'.zip'
        req.headers.append(('Content-Disposition',"attachment; filename*=UTF-8''"+quote(filename,safe='')))
        return mime,payload

    @staticmethod
    def is_latex(row, path):
        return row['lang'].lower() in ('tex', 'latex') if row['kind'] == 'code' else path.lower().endswith('.tex')

    def render_latex(self, db, req, room, row, manifest, path):
        path = path or (next(iter(manifest)) if row['kind'] != 'folder' else '')
        require(manifest.get(path) and self.is_latex(row, path), 400, 'Select a .tex file or LaTeX snippet.')
        require(self.tex_socket, 503, 'The LaTeX compiler is unavailable.')
        engine = req.arg('engine', ENGINES[0])
        require(engine in ENGINES, 400, 'Choose a LaTeX engine.')
        require(self.tex_job.acquire(blocking=False), 503, 'Another document is compiling. Try again shortly.')
        filename = row['name'] if row['kind'] == 'code' else path.split('/')[-1]
        if row['kind'] != 'folder':
            manifest = {'document.tex': manifest[path]}
            path = 'document.tex'
        try:
            with assets.archive(db, room, '', manifest) as archive:
                db.commit()
                self.throttle(req, 'latex', 5)
                pdf = request_pdf(self.tex_socket, archive, path, engine)
            self.member(db, req, room, int(time.time()))
        finally:
            self.tex_job.release()
        filename = (filename[:-4] if filename.lower().endswith('.tex') else filename) + '.pdf'
        req.headers.append(('Content-Disposition', "attachment; filename*=UTF-8''" + quote(filename, safe='')))
        return 'application/pdf', pdf


def create():
    return App(os.getenv('DATA_DIR','data'), os.environ['ADMIN_PASSWORD'],
               os.getenv('APP_URL','http://localhost:3087'), trusted_proxy=os.getenv('TRUSTED_PROXY', ''),
               tex_socket=os.getenv('TEX_SOCKET', ''))


if __name__ == '__main__':
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer

    class LocalServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    with make_server('127.0.0.1',int(os.getenv('PORT','3087')),create(),server_class=LocalServer) as server:
        server.serve_forever()
