import base64
import gzip
import io
import json
import sqlite3
import tempfile
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from wsgiref.util import setup_testing_defaults

import assets
from server import App, STATIC_PREFIX, load_web

ORIGIN = 'https://rooms.example.test'
PASSWORD = 'testowe hasło 24 '


def make_packet(name, kind, entries, mode=None, note=''):
    meta = {
        'name': name,
        'kind': kind,
        'mode': mode,
        'note': note,
        'entries': [{'path': path, 'size': len(data) if data is not None else None}
                    for path, data in entries.items()],
    }
    header = json.dumps(meta).encode()
    return len(header).to_bytes(4, 'big') + header + b''.join(data for data in entries.values() if data is not None)


def make_share(text, *packets):
    header = json.dumps({'text': text, 'sizes': [len(packet) for packet in packets]}).encode()
    return len(header).to_bytes(4, 'big') + header + b''.join(packets)


class Client:
    def __init__(self, app):
        self.app = app
        self.cookies = {}

    def call(self, method, path, data=None, origin=ORIGIN, accept_encoding=''):
        if isinstance(data, bytes):
            payload = data
        else:
            payload = json.dumps(data).encode() if data is not None else b''
        target = urlsplit(path)
        cookie = '; '.join(pair for (prefix, _), pair in self.cookies.items() if target.path.startswith(prefix))
        env = {}
        setup_testing_defaults(env)
        env.update(REQUEST_METHOD=method, PATH_INFO=target.path, QUERY_STRING=target.query,
                   HTTP_ACCEPT_ENCODING=accept_encoding,
                   CONTENT_LENGTH=str(len(payload)), HTTP_COOKIE=cookie, HTTP_ORIGIN=origin, HTTP_X_TEMPCHAT='1')
        env['wsgi.input'] = io.BytesIO(payload)
        result = {}

        def start(status, headers):
            result.update(status=int(status.split()[0]), headers=dict(headers))

        response = self.app(env, start)
        try:
            body = b''.join(response)
        finally:
            if hasattr(response, 'close'):
                response.close()
        headers = result['headers']
        if headers.get('Content-Encoding') == 'gzip':
            if len(body) != int(headers['Content-Length']):
                raise AssertionError('Compressed body has an incorrect Content-Length')
            body = gzip.decompress(body)
        if headers.get('Set-Cookie'):
            jar = SimpleCookie(headers['Set-Cookie'])
            for name, item in jar.items():
                key = (item['path'], name)
                if item['max-age'] == '0':
                    self.cookies.pop(key, None)
                else:
                    self.cookies[key] = f'{name}={item.value}'
        if headers['Content-Type'].startswith('application/json'):
            body = json.loads(body)
        return result['status'], body, headers


class TempChatTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.app = App(directory.name, PASSWORD, ORIGIN, sweep=False)
        self.admin, self.ala, self.ola = [Client(self.app) for _ in range(3)]

    def call(self, client, expected, method, path, data=None, **kwargs):
        status, body, _ = client.call(method, path, data, **kwargs)
        self.assertEqual(status, expected, body if type(body) is not bytes else body[:150])
        return body

    def room(self, hours=24):
        self.call(self.admin, 200, 'POST', '/api/admin/login', {'password': PASSWORD})
        room = self.call(self.admin, 200, 'POST', '/api/admin/rooms', {'title': 'Projekt', 'hours': hours})
        self.code = room['code']
        self.base = '/api/room/' + self.code + '/'
        self.call(self.ala, 200, 'POST', self.base + 'join', {'nick': 'Ala'})
        return self.base

    def save(self, data, expected=200, client=None):
        return self.call(client or self.ala, expected, 'POST', self.base + 'assets', data)

    def test_account_invites_are_single_use_and_only_admins_can_create_accounts(self):
        self.call(self.ala, 401, 'POST', '/api/admin/users', {'username': 'alex'})
        self.call(self.admin, 200, 'POST', '/api/admin/login', {'password': PASSWORD})
        invite = self.call(self.admin, 200, 'POST', '/api/admin/users', {'username': 'Alex'})
        endpoint = f'/api/admin/users/{invite["id"]}'
        newer = self.call(self.admin, 200, 'POST', endpoint + '/invite')
        self.call(self.admin, 409, 'POST', '/api/admin/users', {'username': 'alex'})
        self.call(self.ala, 404, 'POST', '/api/account/claim', {'invite': invite['invite'], 'password': PASSWORD})
        self.call(self.ala, 200, 'POST', '/api/account/claim', {'invite': newer['invite'], 'password': PASSWORD})
        self.call(self.ola, 404, 'POST', '/api/account/claim', {'invite': newer['invite'], 'password': PASSWORD})
        self.assertEqual(self.call(self.ala, 200, 'GET', '/api/account/rooms')['room_limit'], 3)
        self.call(self.ala, 401, 'GET', '/api/admin/users')
        self.assertNotIn('invite_hash', self.call(self.admin, 200, 'GET', '/api/admin/users')[0])
        self.call(self.ala, 200, 'POST', '/api/account/logout')
        self.call(self.ala, 401, 'GET', '/api/account/rooms')
        self.call(self.ala, 401, 'POST', '/api/account/login', {'username': 'alex', 'password': 'wrong password'})
        self.call(self.ala, 200, 'POST', '/api/account/login', {'username': 'Alex', 'password': PASSWORD})
        self.assertEqual(self.call(self.ala, 200, 'GET', '/api/account/rooms')['username'], 'alex')
        self.call(self.admin, 404, 'POST', endpoint + '/invite')

    def test_password_reset_requires_confirmation_is_single_use_and_revokes_sessions(self):
        self.call(self.admin, 200, 'POST', '/api/admin/login', {'password': PASSWORD})
        invite = self.call(self.admin, 200, 'POST', '/api/admin/users', {'username': 'reset-me'})
        endpoint = f'/api/admin/users/{invite["id"]}/reset-password'
        self.call(self.ala, 200, 'POST', '/api/account/claim', {'invite': invite['invite'], 'password': PASSWORD})
        self.call(self.ola, 200, 'POST', '/api/account/login', {'username': 'reset-me', 'password': PASSWORD})
        self.call(self.ala, 401, 'POST', endpoint)
        old_link = self.call(self.admin, 200, 'POST', endpoint)
        new_link = self.call(self.admin, 200, 'POST', endpoint)
        self.call(self.ola, 200, 'GET', '/api/account/rooms')
        reset_url = '/api/account/reset-password'
        new_password = 'new account password'
        body = {'password': new_password, 'confirm_password': new_password}
        anonymous = Client(self.app)
        self.call(anonymous, 404, 'POST', reset_url, {**body, 'reset': old_link['reset']})
        self.call(anonymous, 404, 'POST', '/api/account/claim', {'password': new_password, 'invite': new_link['reset']})
        self.call(anonymous, 400, 'POST', reset_url, {
            **body, 'confirm_password': 'mismatched password', 'reset': new_link['reset'],
        })
        self.call(anonymous, 200, 'POST', reset_url, {**body, 'reset': new_link['reset']})
        self.call(anonymous, 404, 'POST', reset_url, {**body, 'reset': new_link['reset']})
        for client in (self.ala, self.ola, anonymous):
            self.call(client, 401, 'GET', '/api/account/rooms')
        self.call(anonymous, 401, 'POST', '/api/account/login', {'username': 'reset-me', 'password': PASSWORD})
        self.call(anonymous, 200, 'POST', '/api/account/login', {'username': 'reset-me', 'password': new_password})

    def test_admin_can_rename_suspend_restore_and_delete_an_account_without_closing_its_rooms(self):
        self.call(self.admin, 200, 'POST', '/api/admin/login', {'password': PASSWORD})
        invite = self.call(self.admin, 200, 'POST', '/api/admin/users', {'username': 'host'})
        endpoint = f'/api/admin/users/{invite["id"]}'
        self.call(self.ala, 200, 'POST', '/api/account/claim', {'invite': invite['invite'], 'password': PASSWORD})
        room = self.call(self.ala, 200, 'POST', '/api/account/rooms', {'title': 'Keep this room'})
        self.call(self.ala, 401, 'DELETE', endpoint)
        self.call(self.admin, 200, 'POST', '/api/admin/users', {'username': 'taken'})
        self.call(self.admin, 409, 'PATCH', endpoint, {'username': 'Taken'})
        self.call(self.admin, 200, 'PATCH', endpoint, {'username': 'new-host', 'room_limit': 2})
        self.assertEqual(self.call(self.ala, 200, 'GET', '/api/account/rooms')['username'], 'new-host')
        reset = self.call(self.admin, 200, 'POST', endpoint + '/reset-password')
        self.call(self.admin, 200, 'PATCH', endpoint, {'disabled': True})
        self.call(self.ala, 401, 'GET', '/api/account/rooms')
        login = {'username': 'new-host', 'password': PASSWORD}
        self.call(self.ala, 401, 'POST', '/api/account/login', login)
        self.call(self.admin, 404, 'POST', endpoint + '/reset-password')
        self.call(self.admin, 200, 'PATCH', endpoint, {'disabled': False})
        self.call(self.ala, 404, 'POST', '/api/account/reset-password', {
            'reset': reset['reset'], 'password': PASSWORD, 'confirm_password': PASSWORD,
        })
        self.call(self.ala, 200, 'POST', '/api/account/login', login)
        self.call(self.admin, 200, 'DELETE', endpoint)
        self.call(self.ala, 401, 'GET', '/api/account/rooms')
        self.call(self.ala, 401, 'POST', '/api/account/login', login)
        kept = self.call(self.admin, 200, 'GET', f'/api/admin/rooms/{room["code"]}')
        self.assertEqual(kept['title'], 'Keep this room')
        self.assertIsNone(kept['owner'])
        recreated = self.call(self.admin, 200, 'POST', '/api/admin/users', {'username': 'new-host'})
        self.assertNotEqual(recreated['id'], invite['id'])
        self.call(self.admin, 404, 'DELETE', endpoint)

    def test_room_quota_is_atomic_and_owners_can_only_manage_their_rooms(self):
        self.room()
        invitation = self.call(self.admin, 200, 'POST', '/api/admin/users', {'username': 'host', 'room_limit': 1})
        self.call(self.ala, 200, 'POST', '/api/account/claim', {'invite': invitation['invite'], 'password': PASSWORD})
        other = Client(self.app)
        other.cookies.update(self.ala.cookies)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda client: client.call('POST', '/api/account/rooms', {'title': 'Host room'}),
                                    (self.ala, other)))
        self.assertEqual(sorted(status for status, *_ in results), [200, 409])
        code = next(body['code'] for status, body, _ in results if status == 200)
        own_room = '/api/account/rooms/' + code
        self.call(self.ala, 200, 'PATCH', own_room, {'title': 'Renamed'})
        self.call(self.ala, 404, 'DELETE', '/api/account/rooms/' + self.code)
        self.call(self.ola, 401, 'DELETE', own_room)
        self.call(self.ola, 200, 'POST', '/api/room/' + code + '/join', {'nick': 'Guest without account'})
        self.assertEqual(self.call(self.ala, 200, 'GET', '/api/account/rooms')['rooms'][0]['title'], 'Renamed')
        self.call(self.ala, 200, 'DELETE', own_room)
        self.call(self.ala, 200, 'POST', '/api/account/rooms', {'title': 'Replacement room'})
        self.call(self.admin, 200, 'PATCH', f'/api/admin/users/{invitation["id"]}', {'room_limit': 0})
        self.assertEqual(self.call(self.ala, 200, 'GET', '/api/account/rooms')['room_limit'], 0)
        self.assertEqual(len(self.call(self.admin, 200, 'GET', '/api/admin/rooms')), 2)

    def test_asset_deletion_removes_versions_redacts_chat_and_keeps_shared_blobs(self):
        base = self.room()
        self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Other'})
        upload = make_packet('mistake.txt', 'file', {'mistake.txt': b'shared bytes'})
        saved = self.call(self.ala, 200, 'POST', base + 'share', make_share('Keep this caption', upload))['attachments'][0]
        asset = saved['asset']
        version = self.save(make_packet('mistake.txt', 'file', {'mistake.txt': b'unique bytes'}, 'version'))['num']
        keep = self.save(make_packet('copy.txt', 'file', {'copy.txt': b'shared bytes'}))['asset']
        path = base + f'assets/{asset}/{version}/delete'
        self.call(self.ola, 403, 'DELETE', path)
        self.call(self.ala, 409, 'DELETE', base + f'assets/{asset}/1/delete')
        self.call(self.ala, 200, 'DELETE', path)
        self.call(self.ala, 404, 'GET', base + f'assets/{asset}/1/download')
        self.assertEqual(self.call(self.ala, 200, 'GET', base + f'assets/{keep}/1/download'), b'shared bytes')
        self.assertEqual(self.call(self.ola, 200, 'GET', base + 'upload-visibility'), [{'asset': asset, 'deleted': 1}])
        message = self.call(self.ola, 200, 'GET', base + 'messages')[0]
        self.assertEqual(message['body'], 'Keep this caption')
        self.assertEqual(message['attachments'], [{'asset': asset, 'num': 1, 'deleted': True}])
        self.assertEqual(self.call(self.ola, 200, 'GET', base + 'room-search?q=mistake.txt')['messages']['items'], [])
        replacement = self.save(upload)
        self.assertNotEqual(replacement['asset'], asset)
        with closing(self.app.connect()) as db:
            self.assertEqual([row['data'] for row in db.execute('SELECT data FROM blobs')], [b'shared bytes'])

    def test_delete_inside_folder_creates_a_new_version_and_leaves_other_paths(self):
        base = self.room()
        saved = self.save(make_packet('folder', 'folder', {'src/a.txt': b'old', 'keep.txt': b'keep'}))
        url = base + f'assets/{saved["asset"]}'
        removed = self.call(self.admin, 200, 'DELETE',
                            f'/api/admin/rooms/{self.code}/assets/{saved["asset"]}/1/delete?path=src/a.txt')
        self.assertEqual((removed['num'], removed['path']), (2, 'src'))
        self.call(self.ala, 404, 'GET', url + '/2/download?path=src/a.txt')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/1/download?path=src/a.txt'), b'old')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/2/download?path=keep.txt'), b'keep')

    def test_links_from_messages_and_captions_are_searchable_and_backfilled(self):
        base = self.room()
        address = 'https://example.com/doc?x=1&y=2#part'
        self.call(self.ala, 200, 'POST', base + 'messages', {
            'kind': 'text', 'body': f'[Project notes]({address}).\n\n`https://example.com/inline`\n\n'
                                    '~~~\nhttps://example.com/fenced\n~~~',
        })
        self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'code', 'body': 'https://example.org/code'})
        packet = make_packet('notes.txt', 'file', {'notes.txt': b'notes'})
        self.call(self.ala, 200, 'POST', base + 'share', make_share(f'{address} and www.example.org.', packet))
        catalog = self.call(self.ala, 200, 'GET', base + 'catalog')['links']
        self.assertEqual([(item['url'], item['name']) for item in catalog], [
            ('http://www.example.org', 'www.example.org'), (address, 'Project notes'),
        ])
        hit = self.call(self.ala, 200, 'GET', base + 'room-search?q=project+notes')['assets']['items'][0]
        self.assertEqual((hit['entry_kind'], hit['url']), ('link', address))
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'search?category=links&q=part')['items'][0]['url'],
                         address)
        self.call(self.ola, 401, 'GET', base + 'catalog')
        with closing(self.app.connect()) as db, db:
            db.execute('DELETE FROM room_links')
            db.execute('PRAGMA user_version=0')
        self.ala.app = App(self.directory, PASSWORD, ORIGIN, sweep=False)
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'catalog')['links'], catalog)
        self.call(self.admin, 200, 'DELETE', '/api/admin/rooms/' + self.code)
        with closing(self.app.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM room_links').fetchone()[0], 0)

    def test_rename_single_and_nested_files_preserves_versions_and_checks_conflicts(self):
        base = self.room()
        first = self.save(make_packet('example.txt', 'file', {'example.txt': b'data'}))
        self.save(make_packet('taken.txt', 'file', {'taken.txt': b'taken'}))
        url = base + f'assets/{first["asset"]}'
        self.call(self.ola, 401, 'POST', url + '/1/rename', {'name': 'draft.txt'})
        self.call(self.ala, 409, 'POST', url + '/1/rename', {'name': 'taken.txt'})
        self.call(self.ala, 400, 'POST', url + '/1/rename', {'name': '../escape.txt'})
        self.assertEqual(self.call(self.ala, 200, 'POST', url + '/1/rename', {'name': 'draft.txt'})['num'], 2)
        self.call(self.ala, 409, 'POST', url + '/1/rename', {'name': 'stale.txt'})
        self.assertEqual(self.call(self.ala, 200, 'GET', url)['name'], 'draft.txt')
        for num, name in ((1, 'example.txt'), (2, 'draft.txt')):
            status, body, headers = self.ala.call('GET', f'{url}/{num}/download')
            self.assertEqual((status, body), (200, b'data'))
            self.assertTrue(headers['Content-Disposition'].endswith(name))
        folder = self.save(make_packet('project', 'folder', {'src/a.txt': b'old', 'src/b.txt': b'keep'}))
        url = base + f'assets/{folder["asset"]}'
        action = url + '/1/rename?path=src/a.txt'
        self.call(self.ala, 409, 'POST', action, {'name': 'b.txt'})
        saved = self.call(self.ala, 200, 'POST', action, {'name': 'renamed.md'})
        self.assertEqual((saved['num'], saved['path']), (2, 'src/renamed.md'))
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/2/download?path=src/b.txt'), b'keep')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/1/download?path=src/a.txt'), b'old')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/2/download?path=src/renamed.md'), b'old')

    def test_file_and_code_can_replace_each_other_and_restore_the_original_kind(self):
        base = self.room()
        file = self.save(make_packet('notes.txt', 'file', {'notes.txt': b'first\nold\n'}))
        asset = file['asset']
        url = base + f'assets/{asset}'
        code = {'kind': 'code', 'asset': asset, 'body': 'first\nnew\n', 'lang': 'python'}
        self.call(self.ala, 409, 'POST', base + 'messages', code)
        self.assertEqual(self.call(self.ala, 200, 'POST', base + 'messages', {**code, 'version': 1})['num'], 2)
        diff = self.call(self.ala, 200, 'GET', url + '/2/changes?path=fragment&format=split')
        self.assertEqual(diff['blocks'][0][0],
                         {'before': [1, 'first'], 'after': [1, 'first'], 'changed': False})
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'catalog')['codes'][0]['id'], asset)
        replacement = make_packet('replacement.csv', 'file', {'replacement.csv': b'a,b\n1,2\n'})
        self.call(self.ala, 400, 'POST', url + '/1/replace', replacement)
        self.assertEqual(self.call(self.ala, 200, 'POST', url + '/2/replace', replacement)['num'], 3)
        self.call(self.ala, 409, 'POST', url + '/2/replace', replacement)
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/3/preview')['type'], 'table')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/1/download'), b'first\nold\n')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/2/preview')['lang'], 'python')
        self.assertEqual(self.call(self.ala, 200, 'POST', url + '/2/restore')['num'], 4)
        same_name = make_packet('notes.txt', 'file', {'notes.txt': b'last'}, 'version')
        self.assertEqual(self.call(self.ala, 200, 'POST', base + 'share-conflicts', {
            'items': [{'name': 'notes.txt', 'kind': 'file'}],
        })['conflicts'], [{'version': True}])
        attached = self.call(self.ala, 200, 'POST', base + 'share', make_share('', same_name))['attachments'][0]
        self.assertEqual((attached['asset'], attached['num']), (asset, 5))
        history = self.call(self.ala, 200, 'GET', url)['history']
        self.assertEqual([item['kind'] for item in history], ['file', 'code', 'file', 'code', 'file'])

    def test_static_pages_and_health(self):
        for path in ('/', '/admin', '/r/001234', '/app.js', '/asset-view.js', '/files.js', '/ui.js', '/style.css',
                     '/markdown.mjs', '/vendor/markdown-it.mjs', '/vendor/fonts/FiraCode-Regular.woff2',
                     '/room-search.js', '/pdf-preview.js', '/vendor/pdfjs/pdf.min.mjs', '/vendor/pdfjs/pdf.worker.min.mjs'):
            with self.subTest(path=path):
                self.assertTrue(self.call(self.ala, 200, 'GET', path))
        self.assertIn(b'<html lang="en">', self.call(self.ala, 200, 'GET', '/'))
        self.assertEqual(self.call(self.ala, 200, 'GET', '/api/health'), {'ok': True})

    def test_only_versioned_static_assets_are_cacheable(self):
        for path in ('/', '/admin', '/account', '/r/001234'):
            status, html, headers = self.ala.call('GET', path, accept_encoding='gzip, br')
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(headers['Content-Encoding'], 'gzip')
            for name in ('app.js', 'ui.js', 'style.css'):
                self.assertIn(f'"{STATIC_PREFIX}/{name}"'.encode(), html)
        for path in ('/app.js', '/style.css', '/vendor/markdown-it.mjs', '/vendor/pdfjs/pdf.worker.min.mjs'):
            _, original, headers = self.ala.call('GET', path)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            status, body, headers = self.ala.call('GET', STATIC_PREFIX + path, accept_encoding='br, GZip; q=0.8')
            self.assertEqual((status, body), (200, original))
            self.assertEqual(headers['Vary'], 'Accept-Encoding')
            self.assertIn('immutable', headers['Cache-Control'])
            self.assertEqual(headers['Content-Encoding'], 'gzip')
            self.assertLess(int(headers['Content-Length']), len(body))
        for path in ('/app.js', '/vendor/fonts/FiraCode-Regular.woff2'):
            _, body, headers = self.ala.call('GET', STATIC_PREFIX + path, accept_encoding='gzip;q=0, br')
            self.assertNotIn('Content-Encoding', headers)
            self.assertEqual(body, self.call(self.ala, 200, 'GET', path))
        status, _, headers = self.ala.call('GET', STATIC_PREFIX + '/api/health')
        self.assertEqual((status, headers['Cache-Control']), (404, 'no-store'))

    def test_static_urls_change_when_a_dependency_changes(self):
        with patch('server.STATIC', {'/': 'index.html', '/ui.js': 'ui.js'}):
            root = Path(self.directory)
            (root / 'index.html').write_text('<script src="/static/ui.js"></script>')
            (root / 'ui.js').write_text('one')
            first, _ = load_web(root)
            self.assertEqual(load_web(root)[0], first)
            (root / 'ui.js').write_text('two')
            second, files = load_web(root)
            self.assertNotEqual(second, first)
            self.assertIn(second.encode(), files['index.html'][1])

    def test_gzip_for_large_room_data_keeps_private_responses_out_of_cache(self):
        base = self.room()
        text = 'Test ąęść\n' * 500
        self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': text})
        saved = self.save(make_packet('sample.txt', 'file', {'sample.txt': text.encode()}))
        asset = base + f'assets/{saved["asset"]}/1/'
        for path in (base + 'messages', asset + 'preview', asset + 'edit'):
            status, body, headers = self.ala.call('GET', path, accept_encoding='gzip')
            self.assertEqual(status, 200)
            self.assertEqual(body, self.call(self.ala, 200, 'GET', path))
            self.assertEqual(headers['Content-Encoding'], 'gzip')
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(headers['Vary'], 'Accept-Encoding')
        for path in (base + 'state', asset + 'download'):
            _, _, headers = self.ala.call('GET', path, accept_encoding='gzip')
            self.assertNotIn('Content-Encoding', headers)
            self.assertEqual(headers['Cache-Control'], 'no-store')
        status, _, headers = self.ola.call('GET', base + 'messages', accept_encoding='gzip')
        self.assertEqual((status, headers['Cache-Control']), (401, 'no-store'))

    def test_fresh_presence_poll_does_not_need_a_writer(self):
        with patch('server.time.time', return_value=1_800_000_000) as clock:
            base = self.room()
            with closing(self.app.connect()) as writer, closing(self.app.connect()) as reader:
                writer.execute('BEGIN IMMEDIATE')
                reader.execute('PRAGMA busy_timeout=0')
                with patch.object(self.app, 'connect', return_value=reader):
                    state = self.call(self.ala, 200, 'GET', base + 'state')
                self.assertEqual(state['people'], ['Ala'])
            clock.return_value += 16
            updated = self.call(self.ala, 200, 'GET', base + 'state')
            self.assertEqual(updated['room']['expires'], state['room']['expires'] + 16)

    def test_catalog_revision_tracks_new_links_and_versions_but_not_ordinary_chat(self):
        base = self.room()

        def revision():
            return self.call(self.ala, 200, 'GET', base + 'state')['room']['catalog_revision']

        initial = revision()
        self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': 'Hello!'})
        self.assertEqual(revision(), initial)
        message = {'kind': 'text', 'body': 'https://example.org/'}
        self.call(self.ala, 200, 'POST', base + 'messages', message)
        linked = revision()
        self.assertGreater(linked, initial)
        self.call(self.ala, 200, 'POST', base + 'messages', message)
        self.assertEqual(revision(), linked)
        file = make_packet('sample.txt', 'file', {'sample.txt': b'hello'})
        self.call(self.ala, 200, 'POST', base + 'share', make_share('', file))
        shared = revision()
        self.assertGreater(shared, linked)
        self.save(make_packet('sample.txt', 'file', {'sample.txt': b'updated'}, 'version'))
        self.assertGreater(revision(), shared)

    def test_edit_nested_file_creates_folder_version_without_replacing_unchanged_line(self):
        base = self.room()
        data = self.save(make_packet('Project', 'folder', {
            'docs/example.txt': b'www\nSuper mega test hey!', 'docs/keep.txt': b'keep',
            'image.dat': b'\0',
        }))
        url = base + f'assets/{data["asset"]}/'
        query = '?path=docs/example.txt'
        self.assertTrue(self.call(self.ala, 200, 'GET', url + '1/preview' + query)['editable'])
        edit = self.call(self.ala, 200, 'GET', url + '1/edit' + query)
        self.call(self.ola, 401, 'POST', url + '1/edit' + query, edit)
        self.call(self.ala, 422, 'POST', url + '1/edit?path=image.dat', edit)
        self.assertEqual(self.call(self.ala, 200, 'POST', url + '1/edit' + query, edit)['num'], 1)
        edit['text'] += '\n\naaaa'
        revision = self.call(self.ala, 200, 'POST', url + '1/edit' + query, edit)
        self.assertEqual(revision['num'], 2)
        self.call(self.ala, 409, 'POST', url + '1/edit' + query, {'text': 'stale edit'})
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '2/download?path=docs/keep.txt'), b'keep')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '1/download' + query), b'www\nSuper mega test hey!')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '2/download' + query), edit['text'].encode())
        diff = self.call(self.ala, 200, 'GET', url + '2/changes' + query + '&format=split')
        self.assertEqual(diff['blocks'][0][1], {
            'before': [2, 'Super mega test hey!'], 'after': [2, 'Super mega test hey!'], 'changed': False,
        })
        self.assertEqual([item['after'] for item in diff['blocks'][0] if item['changed']], [[3, ''], [4, 'aaaa']])
        self.call(self.ala, 200, 'POST', url + '2/edit' + query, {'text': edit['text'] + '\n'})
        diff = self.call(self.ala, 200, 'GET', url + '3/changes' + query + '&format=split')
        self.assertEqual(diff['notice'], 'Final newline added.')

    def test_upload_to_tree_commits_only_dropped_paths_and_rejects_stale_versions(self):
        base = self.room()
        project = self.save(make_packet('Project', 'folder', {
            'docs/readme.md': b'old', 'docs/keep.txt': b'keep',
            'empty': None, 'notes.txt': b'notes',
        }))
        url = base + f'assets/{project["asset"]}/'
        updates = make_packet('Project', 'folder', {
            'docs/readme.md': b'\0replacement', 'docs/new.txt': b'',
        })
        self.call(self.ola, 401, 'POST', url + '1/files', updates)
        for path in ('empty', 'docs', 'notes.txt/nested'):
            with self.subTest(path=path):
                collision = make_packet('Project', 'folder', {'unrelated.txt': b'extra', path: b'conflict'})
                self.call(self.ala, 400, 'POST', url + '1/files', collision)
        revision = self.call(self.ala, 200, 'POST', url + '1/files', updates)
        self.assertEqual(revision['num'], 2)
        self.call(self.ala, 409, 'POST', url + '1/files', updates)
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '1/download?path=docs/readme.md'), b'old')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '2/download?path=docs/readme.md'), b'\0replacement')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '2/download?path=docs/new.txt'), b'')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '2/download?path=docs/keep.txt'), b'keep')
        self.call(self.ala, 404, 'GET', url + '2/download?path=unrelated.txt')
        changes = self.call(self.ala, 200, 'GET', url + '2/changes')
        self.assertEqual(changes, [{'path': 'docs/new.txt', 'state': 'added'}, {'path': 'docs/readme.md', 'state': 'changed'}])
        history = self.call(self.ala, 200, 'GET', url.rstrip('/'))['history']
        self.assertEqual(history[0]['size'], len(b'\0replacementkeepnotes'))

    def test_file_and_snippet_share_the_versioned_edit_api(self):
        base = self.room()
        file = self.save(make_packet('program.txt', 'file', {'program.txt': b'first\r\nold\r\n'}))
        snippet = self.call(self.ala, 200, 'POST', base + 'messages',
                            {'kind': 'code', 'title': 'Example', 'body': 'print(1)', 'lang': 'python'})
        for item, edit, expected in (
            (file, {'text': 'first\nnew\n'}, b'first\r\nnew\r\n'),
            (snippet, {'text': 'console.log(2)', 'lang': 'js'}, b'console.log(2)'),
        ):
            with self.subTest(asset=item['asset']):
                url = base + f'assets/{item["asset"]}'
                self.assertTrue(self.call(self.ala, 200, 'GET', url + '/1/preview')['editable'])
                saved = self.call(self.ala, 200, 'POST', url + '/1/edit', {**edit, 'note': 'Edited'})
                self.assertEqual(saved['num'], 2)
                self.assertEqual(self.call(self.ala, 200, 'GET', url + '/2/download'), expected)
                self.assertEqual(self.call(self.ala, 200, 'POST', url + '/2/edit', edit)['num'], 2)
                self.call(self.ala, 409, 'POST', url + '/1/edit', edit)

    def test_chat_share_stores_files_and_caption_in_one_message(self):
        base = self.room()
        file = make_packet('notes.txt', 'file', {'notes.txt': b'original'})
        self.save(file)
        project = make_packet('Project', 'folder', {'sub/a.txt': b'nested', 'empty': None})
        upload = make_share('**Check both**', make_packet('notes.txt', 'file', {'notes.txt': b'original'}, 'copy'), project)
        self.call(self.ola, 401, 'POST', base + 'share', upload)
        saved = self.call(self.ala, 200, 'POST', base + 'share', upload)['attachments']
        self.assertEqual([(item['kind'], item['name']) for item in saved],
                         [('file', 'notes (2).txt'), ('folder', 'Project')])
        chat = self.call(self.ala, 200, 'GET', base + 'messages')
        self.assertEqual(len(chat), 2)
        self.assertEqual((chat[-1]['kind'], chat[-1]['body'], chat[-1]['attachments']),
                         ('share', '**Check both**', saved))
        url = base + f'assets/{saved[1]["asset"]}/1/download?path=sub/a.txt'
        self.assertEqual(self.call(self.ala, 200, 'GET', url), b'nested')
        extra = make_packet('second.txt', 'file', {'second.txt': b'new'})
        with patch('assets.ROOM_BYTES', len(b'originalnested') + len(b'new')):
            last = make_packet('large.txt', 'file', {'large.txt': b'over capacity'})
            self.call(self.ala, 413, 'POST', base + 'share', make_share('', extra, last))
        self.assertEqual(len(self.call(self.ala, 200, 'GET', base + 'messages')), 2)
        catalog = self.call(self.ala, 200, 'GET', base + 'catalog')
        self.assertNotIn('second.txt', {item['name'] for item in catalog['files']})
        self.call(self.ala, 200, 'POST', base + 'share', make_share('', extra))

    def test_chat_share_name_conflicts_require_an_explicit_choice_and_preserve_batch_atomicity(self):
        base = self.room()
        original = self.save(make_packet('report.txt', 'file', {'report.txt': b'original'}))
        items = [{'name': 'fresh.txt', 'kind': 'file'}, {'name': 'report.txt', 'kind': 'file'},
                 {'name': 'report.txt', 'kind': 'folder'}]
        self.assertEqual(self.call(self.ala, 200, 'POST', base + 'share-conflicts', {'items': items}),
                         {'conflicts': [None, {'version': True}, {'version': False}]})
        fresh = make_packet('fresh.txt', 'file', {'fresh.txt': b'draft'})
        report = {'report.txt': b'edited'}
        self.call(self.ala, 409, 'POST', base + 'share', make_share('draft', fresh, make_packet('report.txt', 'file', report)))
        self.assertEqual([item['name'] for item in self.call(self.ala, 200, 'GET', base + 'catalog')['files']], ['report.txt'])
        updated = make_packet('report.txt', 'file', report, 'version')
        copy = make_packet('report.txt', 'file', report, 'copy')
        reserved = make_packet('report (2).txt', 'file', {'report (2).txt': b'explicit name'})
        saved = self.call(self.ala, 200, 'POST', base + 'share', make_share('caption', updated, copy, reserved))['attachments']
        self.assertEqual((saved[0]['asset'], saved[0]['num']), (original['asset'], 2))
        self.assertEqual([item['name'] for item in saved], ['report.txt', 'report (3).txt', 'report (2).txt'])
        self.assertEqual(self.call(self.ala, 200, 'GET', base + f'assets/{original["asset"]}/1/download'), b'original')
        duplicate = {'items': [{'name': 'brand-new.txt', 'kind': 'file'}] * 2}
        self.assertEqual(self.call(self.ala, 200, 'POST', base + 'share-conflicts', duplicate),
                         {'conflicts': [None, {'version': True}]})

    def test_hide_upload_keeps_caption_and_previous_versions_and_supports_restore(self):
        base = self.room()
        self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Ala'})
        name = 'report.txt'
        first = self.save(make_packet(name, 'file', {name: b'earlier'}))
        updated = make_packet(name, 'file', {name: b'mistake'}, 'version')
        extra = make_packet('private.pdf', 'file', {'private.pdf': b'temporary'})
        self.call(self.ala, 200, 'POST', base + 'share', make_share('Keep this caption', updated, extra))
        asset_url = base + f'assets/{first["asset"]}'
        mutation = asset_url + '/2/visibility'
        self.call(self.ola, 403, 'POST', mutation, {'hidden': True})
        self.call(self.ala, 200, 'POST', mutation, {'hidden': True})
        self.call(self.ala, 200, 'POST', mutation, {'hidden': True})
        self.assertEqual(self.call(self.ola, 200, 'GET', base + 'state')['room']['upload_revision'], 1)
        hidden = self.call(self.ola, 200, 'GET', base + 'upload-visibility?after=0')
        self.assertEqual([(item['asset'], item['num'], item['hidden'], item['name']) for item in hidden],
                         [(first['asset'], 2, 1, None)])
        self.assertEqual(self.call(self.ola, 200, 'GET', base + 'hidden-uploads'), [])
        self.assertEqual([row['num'] for row in self.call(self.ala, 200, 'GET', base + 'hidden-uploads')], [2])
        self.assertEqual([row['num'] for row in self.call(self.ola, 200, 'GET', asset_url)['history']], [1])
        self.assertEqual(self.call(self.ola, 200, 'GET', asset_url + '/1/download'), b'earlier')
        for path in ('download', 'preview', 'edit'):
            self.call(self.ola, 404, 'GET', asset_url + '/2/' + path)
        last = self.call(self.ola, 200, 'GET', base + 'messages')[-1]
        self.assertEqual(last['body'], 'Keep this caption')
        self.assertEqual(last['attachments'][0], {'asset': first['asset'], 'num': 2, 'hidden': True})
        self.assertEqual(last['attachments'][1]['name'], 'private.pdf')
        search = self.call(self.ola, 200, 'GET', base + 'message-search?q=caption')
        self.assertEqual(search['items'][0]['files'], 'private.pdf')
        self.assertEqual(len(self.call(self.ola, 200, 'GET', base + 'message-search?q=report.txt')['items']), 1)
        known = '/api/admin/rooms/' + self.code + f'/assets/{first["asset"]}/2/visibility'
        self.call(self.admin, 200, 'POST', known, {'hidden': False})
        self.assertEqual(self.call(self.ola, 200, 'GET', asset_url + '/2/download'), b'mistake')
        changes = self.call(self.ola, 200, 'GET', base + 'upload-visibility?after=1')
        self.assertEqual([(item['hidden'], item['name']) for item in changes], [(0, name)])
        self.call(self.ala, 200, 'POST', mutation, {'hidden': True})
        next_version = self.save(make_packet(name, 'file', {name: b'corrected'}, 'version'))
        self.assertEqual(next_version['num'], 3)
        self.assertIn('+corrected', self.call(self.ola, 200, 'GET', asset_url + '/3/changes?path=report.txt')['text'])

    def test_only_hidden_upload_can_be_replaced_under_its_existing_name(self):
        base = self.room()
        name = 'report.txt'
        first = self.save(make_packet(name, 'file', {name: b'wrong'}))
        asset_url = base + f'assets/{first["asset"]}'
        self.call(self.ala, 200, 'POST', asset_url + '/1/visibility', {'hidden': True})
        self.call(self.ala, 404, 'GET', asset_url)
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'catalog')['files'], [])
        self.assertEqual(self.call(self.ala, 200, 'POST', base + 'share-conflicts',
                                   {'items': [{'name': name, 'kind': 'file'}]}), {'conflicts': [{'version': True}]})
        packet = make_packet(name, 'file', {name: b'corrected'}, 'version')
        uploaded = self.call(self.ala, 200, 'POST', base + 'share', make_share('', packet))['attachments'][0]
        self.assertEqual((uploaded['name'], uploaded['asset'], uploaded['num']), (name, first['asset'], 2))
        self.call(self.ala, 404, 'GET', asset_url + '/1/download')

    def test_migrates_ownership_of_existing_uploaded_files(self):
        base = self.room()
        one = self.save(make_packet('existing.txt', 'file', {'existing.txt': b'file'}))
        packet = make_packet('shared.txt', 'file', {'shared.txt': b'share'})
        two = self.call(self.ala, 200, 'POST', base + 'share', make_share('', packet))['attachments'][0]
        with closing(self.app.connect()) as db:
            db.execute('ALTER TABLE versions DROP COLUMN uploader')
        self.ala.app = App(self.directory, PASSWORD, ORIGIN, sweep=False)
        for item in (one, two):
            path = base + f'assets/{item["asset"]}'
            self.assertTrue(self.call(self.ala, 200, 'GET', path)['history'][0]['mine'])
            self.call(self.ala, 200, 'POST', path + '/1/visibility', {'hidden': True})

    def test_latex_compiles_the_selected_snapshot_with_its_dependencies(self):
        base = self.room()
        draft = b'first version'
        project = {'chapters/main.tex': draft, 'figures/diagram.png': b'figure'}
        created = self.save(make_packet('Project', 'folder', project))
        self.save(make_packet('Project', 'folder', {**project, 'chapters/main.tex': b'new'}, mode='version'))
        prefix = base + f'assets/{created["asset"]}/1/'
        tex = '?path=chapters/main.tex'
        self.assertNotIn('latex', self.call(self.ala, 200, 'GET', prefix + 'preview' + tex))
        self.app.tex_socket = '/test/worker.sock'
        self.assertTrue(self.call(self.ala, 200, 'GET', prefix + 'preview' + tex)['latex'])
        self.call(self.ola, 401, 'POST', prefix + 'latex' + tex)
        self.call(self.ala, 405, 'GET', prefix + 'latex' + tex)
        self.call(self.ala, 400, 'POST', prefix + 'latex?path=figures/diagram.png')
        self.call(self.ala, 400, 'POST', prefix + 'latex' + tex + '&engine=invalid')

        def compile_version(socket_path, package, entry, engine):
            self.assertEqual((socket_path, entry, engine), ('/test/worker.sock', 'chapters/main.tex', 'xelatex'))
            with zipfile.ZipFile(package) as archive:
                self.assertEqual({path: archive.read(path) for path in archive.namelist()}, project)
            return b'%PDF-1.5'

        with patch('server.request_pdf', side_effect=compile_version):
            status, pdf, headers = self.ala.call('POST', prefix + 'latex' + tex + '&engine=xelatex')
            self.assertEqual((status, pdf, headers['Content-Type']), (200, b'%PDF-1.5', 'application/pdf'))
            self.assertTrue(headers['Content-Disposition'].endswith('main.pdf'))

    def test_uploaded_pdf_and_tex_companion_use_the_selected_folder_version(self):
        base = self.room()
        tex = br'\documentclass{article}'
        pdf = b'%PDF-1.7\nuploaded document'
        project = self.save(make_packet('Reports', 'folder', {
            'draft/report.tex': tex, 'draft/report.PDF': pdf, 'draft/invalid.pdf': b'invalid',
        }))
        self.save(make_packet('Reports', 'folder', {'draft/report.tex': tex}, mode='version'))
        url = base + f'assets/{project["asset"]}/'
        source = self.call(self.ala, 200, 'GET', url + '1/preview?path=draft/report.tex')
        self.assertEqual((source['text'], source['pdf_path']), (tex.decode(), 'draft/report.PDF'))
        self.assertNotIn('latex', source)
        new_source = self.call(self.ala, 200, 'GET', url + '2/preview?path=draft/report.tex')
        self.assertNotIn('pdf_path', new_source)
        preview = self.call(self.ala, 200, 'GET', url + '1/preview?path=draft/report.PDF')
        self.assertEqual(preview, {'type': 'pdf', 'tex_path': 'draft/report.tex'})
        download = url + '1/download?path=draft/report.PDF'
        self.call(self.ola, 401, 'GET', download)
        status, body, headers = self.ala.call('GET', download)
        self.assertEqual((status, body, headers['Content-Type']), (200, pdf, 'application/pdf'))
        self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
        invalid = self.call(self.ala, 200, 'GET', url + '1/preview?path=draft/invalid.pdf')
        self.assertEqual(invalid['type'], 'binary')

        standalone = self.save(make_packet('standalone.pdf', 'file', {'standalone.pdf': pdf}))
        prefix = base + f'assets/{standalone["asset"]}/1/'
        self.assertEqual(self.call(self.ala, 200, 'GET', prefix + 'preview'), {'type': 'pdf'})
        self.assertEqual(self.call(self.ala, 200, 'GET', prefix + 'download'), pdf)

    def test_word_diff_marks_only_the_changed_text(self):
        self.assertEqual(assets.diff_words('Zmień szerokość na 12.', 'Zmień szerokość na 18.'), {
            'before': [['Zmień szerokość na ', False], ['12', True], ['.', False]],
            'after': [['Zmień szerokość na ', False], ['18', True], ['.', False]],
        })

    def test_admin_access_and_origin(self):
        path = '/api/admin/login'
        self.call(self.ala, 401, 'GET', '/api/admin/rooms')
        rejected = self.call(self.ala, 401, 'POST', path, {'password': 'złe hasło'})
        self.assertEqual(rejected['error'], 'Incorrect admin password.')
        self.call(self.ala, 403, 'POST', path, {'password': PASSWORD}, origin='https://other.example.test')
        status, _, headers = self.ala.call('POST', path, {'password': PASSWORD})
        self.assertEqual(status, 200)
        self.assertIn('HttpOnly; SameSite=Strict; Path=/api/admin/; Secure', headers['Set-Cookie'])
        self.call(self.ala, 200, 'POST', '/api/admin/logout')
        self.call(self.ala, 401, 'GET', '/api/admin/rooms')

    def test_two_participants_and_room_isolation(self):
        base = self.room()
        self.call(self.ola, 401, 'GET', base + 'messages')
        self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Ola'})
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'state')['people'], ['Ala', 'Ola'])
        self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': 'Cześć'})
        self.call(self.ola, 200, 'POST', base + 'messages',
                  {'kind': 'code', 'lang': 'python', 'body': 'print("dzień dobry")\n'})
        chat = self.call(self.ala, 200, 'GET', base + 'messages')
        self.assertEqual([(m['author'], m['kind']) for m in chat], [('Ala', 'text'), ('Ola', 'code')])
        self.assertEqual([m['mine'] for m in chat], [1, 0])
        self.assertEqual([m['mine'] for m in self.call(self.ola, 200, 'GET', base + 'messages')], [0, 1])
        self.assertNotIn('sender', chat[0])
        snippets = self.call(self.ala, 200, 'GET', base + 'catalog')['codes']
        self.assertEqual(snippets[0]['id'], chat[1]['asset'])
        self.assertEqual(snippets[0]['name'], 'Code snippet')
        item = self.call(self.ala, 200, 'GET', base + f'code/{chat[1]["id"]}')
        self.assertEqual(item['body'], 'print("dzień dobry")\n')
        self.assertNotIn('sender', item)
        other = self.call(self.admin, 200, 'POST', '/api/admin/rooms', {'title': 'Osobny pokój'})
        other_base = '/api/room/' + other['code'] + '/'
        self.call(self.ala, 200, 'POST', other_base + 'join', {'nick': 'Ala'})
        self.call(self.ala, 404, 'GET', other_base + f'code/{item["id"]}')
        self.call(self.ola, 200, 'POST', base + 'leave')
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'state')['people'], ['Ala'])

    def test_same_nick_and_long_message(self):
        base = self.room()
        self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Ala'})
        text = 'Akapit numer jeden.\n\n' * 100
        self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': text})
        item = self.call(self.ola, 200, 'GET', base + 'messages')[0]
        self.assertEqual(item['body'], text)
        self.assertFalse(item['mine'])

    def test_named_code_versions_diff_and_restore(self):
        base = self.room()
        self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Ola'})
        first = self.call(self.ala, 200, 'POST', base + 'messages',
                          {'kind': 'code', 'title': 'Pierwsza funkcja', 'lang': 'python', 'body': 'print(1)\n'})
        asset = first['asset']
        url = base + f'assets/{asset}'
        self.call(self.ola, 200, 'POST', base + 'messages',
                  {'kind': 'code', 'asset': asset, 'lang': 'js', 'body': 'console.log(2)\n', 'note': 'Zmiana języka'})
        history = self.call(self.ala, 200, 'GET', url)['history']
        self.assertEqual([(row['num'], row['lang']) for row in history], [(2, 'js'), (1, 'python')])
        self.assertEqual(history[0]['note'], 'Zmiana języka')
        diff = self.call(self.ala, 200, 'GET', url + '/2/changes?path=fragment')['text']
        self.assertTrue(diff.startswith('--- previous\n+++ selected\n'))
        self.assertIn('-print(1)\n+console.log(2)', diff)
        self.assertEqual(self.call(self.ala, 200, 'POST', url + '/1/restore')['num'], 3)
        restored = self.call(self.ala, 200, 'GET', url + '/3/preview')
        self.assertEqual(restored, {'type': 'text', 'text': 'print(1)\n', 'lang': 'python', 'editable': True})
        catalog = self.call(self.ala, 200, 'GET', base + 'catalog')
        self.assertEqual(catalog['files'], [])
        self.assertEqual([(row['name'], row['num']) for row in catalog['codes']], [('Pierwsza funkcja', 3)])
        history = self.call(self.ala, 200, 'GET', base + 'messages')
        self.assertEqual([(row['name'], row['num'], row['mine']) for row in history],
                         [('Pierwsza funkcja', 1, 1), ('Pierwsza funkcja', 2, 0), ('Pierwsza funkcja', 3, 1)])

    def test_legacy_code_is_migrated_once(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory, 'rooms.sqlite3')
            schema = Path(__file__).resolve().parents[1].joinpath('schema.sql').read_text()
            legacy = (schema.replace(", lang TEXT NOT NULL DEFAULT ''", '')
                      .replace(', owner INTEGER REFERENCES accounts ON DELETE SET NULL', '')
                      .replace(', catalog_revision INTEGER NOT NULL DEFAULT 0', '')
                      .replace(', deleted_revision INTEGER NOT NULL DEFAULT 0', '')
                      .replace('kind TEXT NOT NULL, UNIQUE(asset,num)', 'UNIQUE(asset,num)')
                      .replace(', sender TEXT, attachments TEXT', '')
                      .replace(', close_at INTEGER, history_id TEXT,\n upload_revision INTEGER NOT NULL DEFAULT 0', '')
                      .replace('\n uploader TEXT, hidden INTEGER NOT NULL DEFAULT 0, visibility_revision INTEGER NOT NULL DEFAULT 0,',
                               '\n'))
            now = int(time.time())
            with closing(sqlite3.connect(database)) as db, db:
                db.executescript(legacy)
                db.execute('INSERT INTO rooms VALUES(?,?,?,?,?)', ('000001', 'Stary pokój', 24, now, now + 3600))
                db.execute("INSERT INTO messages VALUES(1,'000001','code','Ala','hello','js',NULL,NULL,?)", (now,))
                db.execute("INSERT INTO assets VALUES(1,'000001','existing.txt','file')")
                db.execute("INSERT INTO versions VALUES(1,1,1,'Ala',?,'','{}',0)", (now,))
            app = App(directory, PASSWORD, ORIGIN, sweep=False)
            client = Client(app)
            base = '/api/room/000001/'
            joined = self.call(client, 200, 'POST', base + 'join', {'nick': 'Ola'})
            self.assertRegex(joined['history_id'], r'^[0-9a-f]{32}$')
            old = self.call(client, 200, 'GET', base + 'messages')[0]
            self.assertEqual((old['id'], old['num'], old['body'], old['mine']), (1, 1, 'hello', 0))
            client.app = App(directory, PASSWORD, ORIGIN, sweep=False)
            self.assertEqual(self.call(client, 200, 'GET', base + 'state')['room']['history_id'], joined['history_id'])
            codes = self.call(client, 200, 'GET', base + 'catalog')['codes']
            self.assertEqual([(item['id'], item['num']) for item in codes], [(old['asset'], 1)])
            files = self.call(client, 200, 'GET', base + 'catalog')['files']
            self.assertEqual([(item['kind'], item['name']) for item in files], [('file', 'existing.txt')])

    def test_file_conflict_history_restore_and_copy(self):
        base = self.room()
        original = make_packet('program.py', 'file', {'program.py': b'print(1)\n'})
        item = self.save(original)
        url = base + f'assets/{item["asset"]}'
        self.save(original, 409)
        self.save(make_packet('program.py', 'file', {'program.py': b'print(2)\n'}, 'version', 'Nowa liczba'))
        history = self.call(self.ala, 200, 'GET', url)['history']
        self.assertEqual([item['num'] for item in history], [2, 1])
        self.assertEqual(history[0]['note'], 'Nowa liczba')
        preview = self.call(self.ala, 200, 'GET', url + '/2/preview')
        self.assertEqual(preview, {'type': 'text', 'text': 'print(2)\n', 'editable': True})
        diff = self.call(self.ala, 200, 'GET', url + '/2/changes?path=program.py')['text']
        self.assertIn('-print(1)\n+print(2)', diff)
        restored = self.call(self.ala, 200, 'POST', url + '/1/restore')
        self.assertEqual(restored['num'], 3)
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/3/download'), b'print(1)\n')
        copied = self.save(make_packet('program.py', 'file', {'program.py': b'print(1)\n'}, 'copy'))
        self.assertNotEqual(copied['asset'], item['asset'])
        names = [item['name'] for item in self.call(self.ala, 200, 'GET', base + 'catalog')['files']]
        self.assertCountEqual(names, ['program.py', 'program (2).py'])

    def test_nested_folder_zip_and_folder_changes(self):
        base = self.room()
        source = {'src': None, 'src/Żółć.java': b'class A {}', 'empty': None, 'old.txt': b''}
        item = self.save(make_packet('Projekt', 'folder', source))
        url = base + f'assets/{item["asset"]}'
        entries = self.call(self.ala, 200, 'GET', url + '/1/preview')['entries']
        self.assertIn({'path': 'empty', 'dir': True}, entries)
        self.assertIn({'path': 'src/Żółć.java', 'dir': False}, entries)
        payload = self.call(self.ala, 200, 'GET', url + '/1/download')
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            self.assertIn('Projekt/empty/', archive.namelist())
            self.assertEqual(archive.read('Projekt/src/Żółć.java'), b'class A {}')
            self.assertEqual(archive.read('Projekt/old.txt'), b'')
        self.assertEqual(self.call(self.ala, 200, 'GET', url + '/1/download?path=src%2F%C5%BB%C3%B3%C5%82%C4%87.java'),
                         b'class A {}')
        self.save(make_packet('Projekt', 'folder', {'src': None, 'src/Żółć.java': b'class B {}', 'new.txt': b'n'}, 'version'))
        changes = self.call(self.ala, 200, 'GET', url + '/2/changes')
        self.assertEqual({change['path']: change['state'] for change in changes},
                         {'empty': 'removed', 'new.txt': 'added', 'old.txt': 'removed', 'src/Żółć.java': 'changed'})

    def test_invalid_folder_paths_do_not_create_assets(self):
        base = self.room()
        for path in ('../a', '/a', 'a/../b', 'a\\b', 'C:/x', 'a//b'):
            with self.subTest(path=path):
                self.save(make_packet('Test', 'folder', {path: b'x'}), 400)
        self.save(make_packet('Test', 'folder', {'a': b'file', 'a/b': b'child'}), 400)
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'catalog')['files'], [])

    def test_split_diff_compares_selected_versions_and_includes_removed_paths(self):
        base = self.room()
        name, path = 'Project', 'src/app.js'
        first = self.save(make_packet(name, 'folder', {
            path: b'const total = 1;\nreturn total;\n',
            'archive': None,
            'old.txt': b'legacy\n',
        }))
        self.save(make_packet(name, 'folder', {path: b'const total = 2;\nreturn total;\n'}, 'version'))
        self.save(make_packet(name, 'folder', {
            path: b'const total = 3;\nreturn total;\n', 'new.txt': b'new\n',
        }, 'version'))
        url = base + f'assets/{first["asset"]}/3/changes'
        changes = self.call(self.ala, 200, 'GET', url + '?format=split&from=1')
        self.assertIn({'path': 'archive', 'state': 'removed', 'dir': True}, changes)
        self.assertIn({'path': 'old.txt', 'state': 'removed', 'dir': False}, changes)
        diff = self.call(self.ala, 200, 'GET', url + '?format=split&from=1&path=src%2Fapp.js')
        self.assertEqual(diff['blocks'], [[
            {'before': [1, 'const total = 1;'], 'after': [1, 'const total = 3;'], 'changed': True,
             'words': {'before': [['const total = ', False], ['1', True], [';', False]],
                       'after': [['const total = ', False], ['3', True], [';', False]]}},
            {'before': [2, 'return total;'], 'after': [2, 'return total;'], 'changed': False},
        ]])
        removed = self.call(self.ala, 200, 'GET', url + '?format=split&from=1&path=old.txt')
        self.assertEqual(removed['blocks'], [[{'before': [1, 'legacy'], 'after': None, 'changed': True}]])
        self.call(self.ala, 400, 'GET', url + '?from=3')

    def test_raster_image_preview(self):
        base = self.room()
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/WloAAAAASUVORK5CYII=')
        item = self.save(make_packet('pixel.png', 'file', {'pixel.png': png}))
        preview = self.call(self.ala, 200, 'GET', base + f'assets/{item["asset"]}/1/preview')
        self.assertEqual(preview['type'], 'image')
        self.assertTrue(preview['source'].startswith('data:image/png;base64,'))
        self.assertEqual(base64.b64decode(preview['source'].split(',', 1)[1]), png)

    def test_large_folder_search_pages_paths_in_latest_versions(self):
        base = self.room()
        entries = {f'inputs/{index:05}/' + 'report-' + 'a' * 105 + '.csv': b''
                   for index in range(10_000)}
        packet = make_packet('Project', 'folder', entries)
        self.assertGreater(int.from_bytes(packet[:4], 'big'), assets.MAX_HEADER // 4)
        item = self.save(packet)
        url = base + f'assets/{item["asset"]}/1/preview'
        self.assertEqual(len(self.call(self.ala, 200, 'GET', url)['entries']), 10_000)
        self.call(self.ola, 401, 'GET', base + 'search?q=report')
        search = base + 'search?q=report'
        page = self.call(self.ala, 200, 'GET', search)
        self.assertEqual(len(page['items']), 60)
        self.assertEqual(page['next'], 60)
        second = self.call(self.ala, 200, 'GET', search + '&offset=60')
        self.assertTrue({item['path'] for item in page['items']}.isdisjoint(item['path'] for item in second['items']))
        exact = self.call(self.ala, 200, 'GET', base + 'search?q=project%2Finputs%2F09999')
        self.assertEqual([result['path'] for result in exact['items']], [next(reversed(entries))])
        self.save(make_packet('Project', 'folder', {'docs/Notes.txt': b'notes'}, 'version'))
        self.assertEqual(self.call(self.ala, 200, 'GET', search)['items'], [])
        result = self.call(self.ala, 200, 'GET', base + 'search?q=notes&category=files')['items']
        self.assertEqual([(hit['num'], hit['path']) for hit in result], [(2, 'docs/Notes.txt')])

    def test_delimited_tables_decode_quotes_and_cap_large_previews(self):
        base = self.room()
        csv_source = '\ufeffcity;notes;value\r\nPoznań;"one; two";10\r\nŁódź;"line 1\nline 2";20\r\n'
        item = self.save(make_packet('report.CSV', 'file', {'report.CSV': csv_source.encode()}))
        preview = self.call(self.ala, 200, 'GET', base + f'assets/{item["asset"]}/1/preview')
        self.assertEqual(preview['delimiter'], ';')
        self.assertEqual(preview['rows'], [['city', 'notes', 'value'], ['Poznań', 'one; two', '10'],
                                           ['Łódź', 'line 1\nline 2', '20']])
        self.assertEqual(preview['text'], csv_source.lstrip('\ufeff'))
        tsv_source = ('Name\tRole\nŁucja\tEditor\n' + 'A\tB\n' * 70_000).encode('utf-16')
        item = self.save(make_packet('sheet.tsv', 'file', {'sheet.tsv': tsv_source}))
        preview = self.call(self.ala, 200, 'GET', base + f'assets/{item["asset"]}/1/preview')
        self.assertEqual(preview['rows'][:2], [['Name', 'Role'], ['Łucja', 'Editor']])
        self.assertEqual(len(preview['rows']), 1000)
        self.assertTrue(preview['source_limited'])
        self.assertTrue(preview['rows_limited'])

    def test_latex_file_preview_and_snippet_download(self):
        base = self.room()
        source = r'\section{Wstęp}' + '\n'
        data = source.encode()
        uploaded = self.save(make_packet('notes.tex', 'file', {'notes.tex': data}))
        self.assertEqual(self.call(self.ala, 200, 'GET', base + f'assets/{uploaded["asset"]}/1/preview'),
                         {'type': 'text', 'text': source, 'editable': True})
        for title, expected in [('Notes', 'Notes.tex'), ('Outline.TeX', 'Outline.TeX')]:
            with self.subTest(title=title):
                fragment = self.call(self.ala, 200, 'POST', base + 'messages',
                                     {'kind': 'code', 'title': title, 'lang': 'tex', 'body': source})
                status, payload, headers = self.ala.call('GET', base + f'assets/{fragment["asset"]}/1/download')
                self.assertEqual((status, payload), (200, data))
                self.assertEqual(headers['Content-Disposition'], "attachment; filename*=UTF-8''" + expected)

    def test_concurrent_uploads_have_distinct_versions(self):
        self.room()
        self.call(self.ola, 200, 'POST', self.base + 'join', {'nick': 'Ola'})
        first = self.save(make_packet('test.txt', 'file', {'test.txt': b'1'}))
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.save, make_packet('test.txt', 'file', {'test.txt': content}, 'version'), 200, client)
                       for client, content in [(self.ala, b'2'), (self.ola, b'3')]]
            results = [future.result() for future in futures]
        self.assertEqual({item['num'] for item in results}, {2, 3})
        self.assertEqual({item['asset'] for item in results}, {first['asset']})

    def test_close_cascades_and_revokes_access(self):
        base = self.room()
        self.save(make_packet('file.txt', 'file', {'file.txt': b'content'}))
        self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': 'Rozmowa'})
        self.call(self.ala, 401, 'DELETE', '/api/admin/rooms/' + self.code)
        self.call(self.admin, 200, 'DELETE', '/api/admin/rooms/' + self.code)
        self.call(self.ala, 404, 'GET', base + 'state')
        self.call(self.ola, 404, 'POST', base + 'join', {'nick': 'Ola'})
        with closing(self.app.connect()) as db:
            for table in ['rooms', 'members', 'messages', 'assets', 'versions', 'blobs']:
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)

    def test_room_settings_require_admin_and_support_partial_updates(self):
        base = self.room()
        path = '/api/admin/rooms/' + self.code
        self.call(self.ala, 401, 'GET', path)
        self.call(self.ala, 401, 'PATCH', path, {'title': 'Unauthorized'})
        original = self.call(self.admin, 200, 'GET', path)

        renamed = self.call(self.admin, 200, 'PATCH', path, {'title': '  Updated name  '})['room']
        self.assertEqual(renamed, {**original, 'title': 'Updated name'})
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'state')['room']['title'], 'Updated name')

        extended = self.call(self.admin, 200, 'PATCH', path, {'hours': 36})['room']
        self.assertEqual(extended, {**renamed, 'hours': 36, 'expires': renamed['expires'] + 12 * 3600})
        self.call(self.admin, 400, 'PATCH', path, {})
        self.call(self.admin, 400, 'PATCH', path, {'title': 'Rejected', 'hours': 0})
        self.assertEqual(self.call(self.admin, 200, 'GET', path), extended)
        self.assertEqual(self.call(self.admin, 200, 'PATCH', path, {'hours': 1})['room']['hours'], 1)

        self.call(self.admin, 200, 'POST', '/api/admin/logout')
        self.call(self.admin, 401, 'GET', path)

    def test_retention_rejoin_restart_and_sweep(self):
        base = self.room()
        path = '/api/admin/rooms/' + self.code
        self.call(self.admin, 400, 'PATCH', path, {'hours': 0})
        self.call(self.admin, 200, 'PATCH', path, {'hours': 36})
        self.save(make_packet('file.txt', 'file', {'file.txt': b'content'}))
        self.call(self.ala, 200, 'POST', base + 'leave')
        self.assertEqual(self.call(self.admin, 200, 'GET', '/api/admin/rooms')[0]['online'], 0)
        self.ola.app = App(self.directory, PASSWORD, ORIGIN, sweep=False)
        self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Ola'})
        self.assertEqual(self.call(self.ola, 200, 'GET', base + 'catalog')['files'][0]['name'], 'file.txt')
        with closing(self.app.connect()) as db:
            room = db.execute('SELECT expires,hours FROM rooms WHERE code=?', (self.code,)).fetchone()
            self.assertEqual(room['hours'], 36)
            self.app.clean(db, room['expires'])
            self.assertFalse(db.execute('SELECT 1 FROM blobs').fetchone())
        self.call(self.ola, 404, 'GET', base + 'messages')

    def test_one_hour_retention_starts_when_the_last_participant_leaves(self):
        joined_at = 1_700_000_000
        with patch('server.time.time', return_value=joined_at):
            base = self.room(hours=1)
            self.call(self.admin, 400, 'POST', '/api/admin/rooms', {'title': 'Too short', 'hours': 0})
            self.call(self.ola, 200, 'POST', base + 'join', {'nick': 'Ola'})
            self.save(make_packet('file.txt', 'file', {'file.txt': b'content'}))
            path = '/api/admin/rooms/' + self.code
            initial_expiry = self.call(self.admin, 200, 'GET', path)['expires']

        left_at = joined_at + 20
        with patch('server.time.time', return_value=left_at):
            self.call(self.ala, 200, 'POST', base + 'leave')
            self.assertEqual(self.call(self.admin, 200, 'GET', path)['expires'], initial_expiry)
            self.call(self.ola, 200, 'POST', base + 'leave')
            self.assertEqual(self.call(self.admin, 200, 'GET', path)['expires'], left_at + 3600)

        with closing(self.app.connect()) as db:
            self.app.clean(db, left_at + 3599)
            self.assertTrue(db.execute('SELECT 1 FROM blobs').fetchone())
            self.app.clean(db, left_at + 3600)
            self.assertFalse(db.execute('SELECT 1 FROM blobs').fetchone())

    def test_scheduled_room_closes_with_people_online_and_purges_data(self):
        start = 1_800_000_000
        deadline = start + 600
        with patch('server.time.time', return_value=start) as clock:
            self.call(self.admin, 200, 'POST', '/api/admin/login', {'password': PASSWORD})
            for invalid in (True, start - 1, start, 'tomorrow'):
                self.call(self.admin, 400, 'POST', '/api/admin/rooms', {'title': 'Invalid', 'close_at': invalid})
            room = self.call(self.admin, 200, 'POST', '/api/admin/rooms', {'title': 'Scheduled', 'close_at': deadline})
            path = '/api/admin/rooms/' + room['code']
            self.base = '/api/room/' + room['code'] + '/'
            self.call(self.ala, 200, 'POST', self.base + 'join', {'nick': 'Ala'})
            self.save(make_packet('notes.txt', 'file', {'notes.txt': b'data'}))
            clock.return_value = start + 30
            self.call(self.ala, 200, 'GET', self.base + 'state')
            self.call(self.ala, 200, 'POST', self.base + 'leave')
            saved = self.call(self.admin, 200, 'PATCH', path, {'title': 'Renamed', 'hours': 2})['room']
            self.assertEqual((saved['expires'], saved['close_at']), (deadline, deadline))
            clock.return_value = deadline - 1
            self.call(self.ala, 200, 'POST', self.base + 'join', {'nick': 'Ala'})
            self.assertEqual(self.call(self.admin, 200, 'GET', '/api/admin/rooms')[0]['online'], 1)
            clock.return_value = deadline
            self.call(self.ala, 404, 'GET', self.base + 'state')
            self.call(self.ola, 404, 'POST', self.base + 'join', {'nick': 'Ola'})
            self.assertEqual(self.call(self.admin, 200, 'GET', '/api/admin/rooms'), [])
            with closing(self.app.connect()) as db:
                self.app.clean(db, deadline)
                for table in ('rooms', 'members', 'messages', 'assets', 'versions', 'blobs'):
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)

    def test_room_can_switch_between_fixed_deadline_and_idle_retention(self):
        now = 1_800_000_000
        with patch('server.time.time', return_value=now) as clock:
            base = self.room(hours=2)
            path = '/api/admin/rooms/' + self.code
            fixed = self.call(self.admin, 200, 'PATCH', path, {'close_at': now + 100})['room']
            self.assertEqual(fixed['expires'], now + 100)
            clock.return_value = now + 20
            idle = self.call(self.admin, 200, 'PATCH', path, {'close_at': None})['room']
            self.assertIsNone(idle['close_at'])
            self.assertEqual(idle['hours'], 2)
            clock.return_value = now + 30
            self.call(self.ala, 200, 'POST', base + 'leave')
            self.assertEqual(self.call(self.admin, 200, 'GET', path)['expires'], now + 30 + 7200)

    def test_recent_rooms_survive_leaving_without_extending_room_lifetime(self):
        start = 1_800_000_000
        lookup = '/api/recent-rooms'
        with patch('server.time.time', return_value=start) as clock:
            base = self.room(hours=1)
            joined = self.call(self.ala, 200, 'POST', base + 'join', {'nick': 'Ala'})
            history_id = joined['history_id']
            self.assertEqual(self.call(self.ala, 200, 'GET', base + 'state')['room']['history_id'], history_id)
            self.call(self.ala, 200, 'POST', base + 'leave')
            self.call(self.ala, 401, 'GET', base + 'state')
            path = '/api/admin/rooms/' + self.code
            self.call(self.admin, 200, 'PATCH', path, {'title': 'Updated title'})
            self.call(self.admin, 200, 'POST', '/api/admin/rooms', {'title': 'Unvisited room'})
            query = {'history_ids': ['0' * 32, history_id]}
            expected = {'rooms': [{'history_id': history_id, 'code': self.code, 'title': 'Updated title'}]}
            self.assertEqual(self.call(self.ala, 200, 'POST', lookup, query), expected)
            self.call(self.ola, 403, 'POST', lookup, query, origin='https://other.example.test')
            for invalid in (self.code, [self.code], [history_id] * 26):
                self.call(self.ola, 400, 'POST', lookup, {'history_ids': invalid})
            clock.return_value = start + 3599
            self.assertEqual(self.call(self.ala, 200, 'POST', lookup, query), expected)
            clock.return_value = start + 3600
            self.assertEqual(self.call(self.ala, 200, 'POST', lookup, query), {'rooms': []})

    def test_recent_rooms_exclude_scheduled_and_manually_closed_rooms_and_reused_codes(self):
        start = 1_800_000_000
        lookup = '/api/recent-rooms'
        with patch('server.time.time', return_value=start) as clock:
            base = self.room()
            manual = self.call(self.ala, 200, 'GET', base + 'state')['room']['history_id']
            scheduled = self.call(self.admin, 200, 'POST', '/api/admin/rooms',
                                  {'title': 'Scheduled', 'close_at': start + 30})['code']
            fixed = self.call(self.ala, 200, 'POST', f'/api/room/{scheduled}/join', {'nick': 'Ala'})['history_id']
            query = {'history_ids': [manual, fixed]}
            self.assertEqual(len(self.call(self.ala, 200, 'POST', lookup, query)['rooms']), 2)
            self.call(self.admin, 200, 'DELETE', '/api/admin/rooms/' + self.code)
            with patch('server.secrets.randbelow', return_value=int(self.code)):
                replacement = self.call(self.admin, 200, 'POST', '/api/admin/rooms', {'title': 'Replacement'})
            self.assertEqual(replacement['code'], self.code)
            self.assertEqual([row['code'] for row in self.call(self.ala, 200, 'POST', lookup, query)['rooms']], [scheduled])
            clock.return_value = start + 30
            self.assertEqual(self.call(self.ala, 200, 'POST', lookup, query), {'rooms': []})

    def test_chat_search_finds_old_unicode_messages_and_shared_files(self):
        base = self.room()
        for index in range(30):
            self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': f'Wrocław {index}'})
        packet = make_packet('Raport.pdf', 'file', {'Raport.pdf': b'%PDF-1.7'})
        self.call(self.ala, 200, 'POST', base + 'share', make_share('Załącznik', packet))
        search = base + 'message-search'
        self.call(self.ola, 401, 'GET', search + '?q=Raport')
        self.call(self.ala, 400, 'GET', search + '?q=Raport&before=9999999999999999999')
        page = self.call(self.ala, 200, 'GET', search + '?q=WROC%C5%81AW')
        self.assertEqual(len(page['items']), 25)
        tail = self.call(self.ala, 200, 'GET', search + f'?q=Wroc%C5%82aw&before={page["next"]}')
        self.assertEqual([hit['excerpt'] for hit in tail['items']], [f'Wrocław {n}' for n in range(4, -1, -1)])
        self.assertIsNone(tail['next'])
        self.assertEqual(self.call(self.ala, 200, 'GET', search + '?q=RAPORT.PDF')['items'][0]['files'], 'Raport.pdf')
        target = tail['items'][-1]['id']
        context = self.call(self.ala, 200, 'GET', base + f'messages?around={target}')
        self.assertEqual([item['body'] for item in context], [f'Wrocław {n}' for n in range(5)])
        other = self.call(self.admin, 200, 'POST', '/api/admin/rooms', {'title': 'Private room'})
        other_base = '/api/room/' + other['code'] + '/'
        self.call(self.ola, 200, 'POST', other_base + 'join', {'nick': 'Ola'})
        self.assertEqual(self.call(self.ola, 200, 'GET', other_base + 'message-search?q=Raport')['items'], [])
        self.call(self.ola, 404, 'GET', other_base + f'messages?around={target}')

    def test_room_search_combines_results_and_keeps_both_search_cursors(self):
        base = self.room()
        for index in range(8):
            self.call(self.ala, 200, 'POST', base + 'messages', {'kind': 'text', 'body': f'Workshop note {index}'})
        entries = {f'src/workshop-{index}.txt': b'notes' for index in range(8)}
        project = self.save(make_packet('Project', 'folder', entries))
        self.call(self.ala, 200, 'POST', base + 'messages',
                  {'kind': 'code', 'title': 'Workshop helper', 'lang': 'python', 'body': 'print("Ready")'})
        private = self.save(make_packet('Workshop private.txt', 'file', {'Workshop private.txt': b'private'}))
        self.call(self.ala, 200, 'POST', base + f'assets/{private["asset"]}/1/visibility', {'hidden': True})
        request = base + 'room-search?q=workshop'
        self.call(self.ola, 401, 'GET', request)
        self.call(self.ala, 400, 'GET', base + 'room-search?q=')
        page = self.call(self.ala, 200, 'GET', request)
        messages, matches = page['messages'], page['assets']
        self.assertEqual(len(messages['items']), 6)
        self.assertEqual(matches['items'][0]['name'], 'Workshop helper')
        self.assertEqual(len(matches['items']), 6)
        rest = self.call(self.ala, 200, 'GET', base + f'search?q=workshop&offset={matches["next"]}')
        self.assertCountEqual([item['path'] for item in matches['items'] + rest['items'] if item['id'] == project['asset']],
                              entries)
        tail = self.call(self.ala, 200, 'GET', base + f'message-search?q=workshop&before={messages["next"]}')
        excerpts = [item['excerpt'] for item in messages['items'] + tail['items']]
        self.assertCountEqual([text for text in excerpts if text.startswith('Workshop note')],
                              [f'Workshop note {index}' for index in range(8)])
        self.assertEqual(self.call(self.ala, 200, 'GET', base + 'room-search?q=private'),
                         {'assets': {'items': [], 'next': None}, 'messages': {'items': [], 'next': None}})
