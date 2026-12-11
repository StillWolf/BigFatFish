#!/usr/bin/env python3
"""Offline checks for the host console: auth, host pinning, redaction and the command whitelist."""
import importlib.util
import json
import os
import shutil
from pathlib import Path
import sys
import tempfile
import threading
import subprocess
import time
import unittest
import urllib.error
import urllib.request

SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('fish_console_test', SOURCE / 'scripts/fish-console.py')
console_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(console_mod)

TOKEN = 'synthetic-console-token-0123456789'


class PageScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_page_script_parses(self):
        html = (SOURCE / 'console/index.html').read_text()
        script = html[html.index('<script>') + 8:html.rindex('</script>')]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'page.js'
            path.write_text(script)
            result = subprocess.run(['node', '--check', str(path)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class FakeDocker:
    def containers(self):
        return {'available': True, 'items': [{'Service': 'fish', 'State': 'running', 'Health': 'healthy'}]}

    def compose(self):
        return None


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='fish-console-check-')
        root = Path(self.tmp.name)
        self.saved = {k: getattr(console_mod, k) for k in ('PROJECT', 'APP_DATA', 'TOKEN_PATH', 'CONFIG_PATH')}
        console_mod.CONFIG_PATH = None
        console_mod.PROJECT, console_mod.APP_DATA = root, root / 'data/app'
        console_mod.TOKEN_PATH = root / 'data/console/token'
        (root / '.env').write_text('DEEPSEEK_API_KEY=sk-syntheticsecretvalue123\nFISH_STATUS_PORT=1\n')
        logs = root / 'data/app/logs'; logs.mkdir(parents=True)
        (logs / 'dsh.log').write_text('start\nusing key sk-syntheticsecretvalue123 now\nready\n')
        health = root / 'data/app/health'; health.mkdir(parents=True)
        (health / 'events.jsonl').write_text(json.dumps({'at': 1, 'component': 'qq', 'state': 'online', 'extra': 'x'}) + '\n')
        (health / 'status.json').write_text(json.dumps({'updatedAt': 1, 'qq': {'state': 'online'}}))
        (root / 'data/fish.config.json').write_text(json.dumps({'bot': {'name': '小肥鱼'}, 'qq': {'account': '100000001',
            'family': {'gege': '100000002', 'jiejie': ''}, 'allowGroups': ['100000003']}, 'features': {'diary': True}}))
        fake = root / 'fake-fishctl'
        fake.write_text('#!/bin/sh\necho "ran $*"\necho "token sk-syntheticsecretvalue123"\n')
        fake.chmod(0o700)
        self.console = console_mod.Console(token=TOKEN, bind='127.0.0.1', port=0, fishctl=['sh', str(fake)], docker=FakeDocker())
        self.server = console_mod.ThreadingHTTPServer(('127.0.0.1', 0), console_mod.make_handler(self.console))
        self.port = self.server.server_address[1]
        self.console.allowed_hosts = {f'127.0.0.1:{self.port}'}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(5)
        for k, v in self.saved.items(): setattr(console_mod, k, v)
        self.tmp.cleanup()

    def call(self, path, method='GET', token=TOKEN, host=None):
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        if host: headers['Host'] = host
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method=method, headers=headers,
                                     data=b'' if method == 'POST' else None)
        try:
            with self.opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            body = e.read(); e.close()
            return e.code, json.loads(body or b'{}')

    def test_api_requires_token_and_pinned_host(self):
        self.assertEqual(self.call('/api/overview', token='')[0], 401)
        self.assertEqual(self.call('/api/overview', token='wrong-token-value')[0], 401)
        self.assertEqual(self.call('/api/overview', host='evil.example:80')[0], 421)
        self.assertEqual(self.call('/api/overview')[0], 200)

    def test_overview_has_no_account_numbers(self):
        code, body = self.call('/api/overview')
        self.assertEqual(code, 200)
        self.assertFalse(body['monitor']['reachable'])
        self.assertEqual(body['monitor']['status']['qq']['state'], 'online')
        self.assertEqual(body['events'], [{'at': 1, 'component': 'qq', 'state': 'online'}])
        self.assertEqual(body['config']['qq']['allowGroups'], 1)
        self.assertNotIn('10000000', json.dumps(body))

    def test_logs_are_redacted_and_sources_whitelisted(self):
        code, body = self.call('/api/logs?source=dsh&lines=50')
        self.assertEqual(code, 200)
        self.assertNotIn('syntheticsecret', json.dumps(body))
        self.assertIn('ready', body['lines'])
        self.assertEqual(self.call('/api/logs?source=../../.env')[0], 400)

    def test_only_whitelisted_commands_run(self):
        self.assertEqual(self.call('/api/actions/rm', 'POST')[0], 404)
        self.assertEqual(self.call('/api/actions/status', 'GET')[0], 404)
        code, job = self.call('/api/actions/status', 'POST')
        self.assertEqual(code, 202)
        for _ in range(100):
            _, job = self.call('/api/jobs/' + job['id'])
            if job['state'] != 'running': break
            time.sleep(.05)
        self.assertEqual(job['state'], 'done')
        self.assertIn('ran status', job['output'])
        self.assertNotIn('syntheticsecret', job['output'])

    def test_mutating_commands_are_serialized(self):
        slow = Path(self.tmp.name) / 'slow'
        slow.write_text('#!/bin/sh\nsleep 1\n'); slow.chmod(0o700)
        self.console.settings.actions['restart-fish']['argv'] = ['sh', str(slow)]
        self.assertEqual(self.call('/api/actions/restart-fish', 'POST')[0], 202)
        self.assertEqual(self.call('/api/actions/restart-napcat', 'POST')[0], 409)
        self.assertEqual(self.call('/api/actions/status', 'POST')[0], 202)

    def test_compose_ps_formats(self):
        self.assertEqual(console_mod.parse_compose_ps('[{"Service":"fish","State":"running"}]')[0]['Service'], 'fish')
        rows = console_mod.parse_compose_ps('{"Service":"fish"}\n{"Service":"napcat"}\n')
        self.assertEqual([r['Service'] for r in rows], ['fish', 'napcat'])

    def test_native_layout_uses_private_settings(self):
        root = Path(self.tmp.name)
        nap = '%d.%04d' % (30 + os.getpid() % 50, int(time.time() * 1000) % 10000)  # unique sleep argument
        (root / 'data/health').mkdir(parents=True)
        (root / 'data/health/events.jsonl').write_text(json.dumps({'at': 2, 'component': 'tts', 'state': 'ready'}) + '\n')
        (root / 'host.log').write_text('native line\n')
        (root / 'data/console').mkdir(parents=True)
        (root / 'data/console/console.json').write_text(json.dumps({'mode': 'native', 'dataDir': 'data',
            'logs': [{'id': 'dsh', 'label': 'DSH', 'path': str(root / 'host.log')}, {'id': '../bad', 'path': '/etc/passwd'},
                     {'id': 'live', 'process': 'sleep ' + nap}],
            'processes': [{'id': 'sleeper', 'label': '测试进程', 'match': 'sleep ' + nap}],
            'qqLoginQr': 'qr.png',
            'actions': [{'id': 'hello', 'label': '问候', 'argv': ['sh', '-c', 'echo native-ok'], 'mutating': False},
                        {'id': 'shell', 'argv': 'rm -rf /'}]}))
        out = (root / 'sleeper.out').open('w'); out.write('from stdout\n'); out.flush()
        sleeper = subprocess.Popen(['sleep', nap], stdout=out)
        out.close()
        try:
            settings = console_mod.Settings.load(['unused'])
            self.assertEqual(settings.mode, 'native')
            self.assertEqual(list(settings.logs), ['dsh', 'live'])
            self.assertEqual(list(settings.actions), ['hello'])
            self.console.settings = settings
            self.console.jobs.actions = settings.actions
            _, body = self.call('/api/overview')
            self.assertEqual(body['mode'], 'native')
            self.assertEqual(body['events'][0]['component'], 'tts')
            proc = body['processes'][0]
            self.assertTrue(proc['running']); self.assertEqual(proc['pid'], sleeper.pid)
            self.assertNotIn(nap, json.dumps(body))
            self.assertEqual(self.call('/api/logs?source=dsh')[1]['lines'], ['native line'])
            self.assertEqual(self.call('/api/logs?source=live')[1]['lines'], ['from stdout'])
            self.assertEqual(self.call('/api/actions/status', 'POST')[0], 404)
            self.assertIsNone(body['qqLogin']['qrUpdatedAt'])
            self.assertEqual(self.call('/api/qq-login-qr')[0], 404)
            (root / 'qr.png').write_bytes(b'\x89PNG fake')
            _, body = self.call('/api/overview')
            self.assertIsNotNone(body['qqLogin']['qrUpdatedAt'])
            req = urllib.request.Request(f'http://127.0.0.1:{self.port}/api/qq-login-qr', headers={'Authorization': 'Bearer ' + TOKEN})
            with self.opener.open(req, timeout=10) as r:
                self.assertEqual((r.headers['Content-Type'], r.read()), ('image/png', b'\x89PNG fake'))
            (root / 'data/health/status.json').write_text(json.dumps({'qq': {'state': 'online'}}))
            self.assertIsNone(self.call('/api/overview')[1]['qqLogin']['qrUpdatedAt'])
            self.assertEqual(self.call('/api/qq-login-qr')[0], 404)
            (root / 'data/health/status.json').write_text(json.dumps({'qq': {'state': 'offline'}}))
            old = time.time() - 600
            os.utime(root / 'qr.png', (old, old))
            self.assertEqual(self.call('/api/qq-login-qr', token='')[0], 401)
            self.assertEqual(self.call('/api/qq-login-qr')[0], 404)
            code, job = self.call('/api/actions/hello', 'POST')
            self.assertEqual(code, 202)
            for _ in range(100):
                _, job = self.call('/api/jobs/' + job['id'])
                if job['state'] != 'running': break
                time.sleep(.05)
            self.assertIn('native-ok', job['output'])
        finally:
            sleeper.kill(); sleeper.wait()

    def test_diary_shows_shared_text_and_only_private_metadata(self):
        root = Path(self.tmp.name)
        state, shared, private = root / 'state', root / 'shared', root / 'private'
        for d in (state, shared, private): d.mkdir()
        for book in ('shared', 'private'):
            (state / f'2026-11-27-{book}.json').write_text(json.dumps({'date': '2026-11-27', 'book': book, 'stage': 'final',
                'characters': 12, 'factCount': 3, 'writtenAt': '2026-11-27T22:50:00+08:00', 'sha256': 'x'}))
        (state / 'runtime.json').write_text(json.dumps({'nextScheduledAt': '2026-11-28T22:50:00+08:00', 'pid': 1}))
        (shared / '2026-11-27.md').write_text('# 2026-11-27 · 晴天\n\n今天吃了鱼。\n')
        (private / '2026-11-27.md').write_text('# 2026-11-27 · 秘密\n\nsecret-private-text\n')
        self.console.settings.diary = {'stateDir': state, 'sharedDir': shared, 'privateDir': private, 'privateReadable': False}
        code, index = self.call('/api/diary')
        self.assertEqual(code, 200)
        self.assertEqual(index['days'][0]['private']['characters'], 12)
        self.assertNotIn('sha256', json.dumps(index)); self.assertNotIn('secret', json.dumps(index))
        code, entry = self.call('/api/diary/shared/2026-11-27')
        self.assertEqual((code, entry['title'], entry['text']), (200, '2026-11-27 · 晴天', '今天吃了鱼。'))
        self.assertEqual(self.call('/api/diary/private/2026-11-27')[0], 403)
        self.assertEqual(self.call('/api/diary/shared/../x')[0], 404)
        self.assertEqual(self.call('/api/diary/shared/2026-01-01')[0], 404)
        self.assertEqual(self.call('/api/diary/other/2026-11-27')[0], 400)
        self.assertEqual(self.call('/api/diary/shared/2026-11-27', token='')[0], 401)
        self.console.settings.diary['privateReadable'] = True
        self.assertEqual(self.call('/api/diary/private/2026-11-27')[1]['text'], 'secret-private-text')

    def test_offline_qq_gets_a_fresh_qr_from_napcat(self):
        import hashlib
        from http.server import BaseHTTPRequestHandler
        root = Path(self.tmp.name)
        qr, token_file = root / 'qr.png', root / 'webui.json'
        qr.write_bytes(b'old'); os.utime(qr, (1, 1))
        token_file.write_text(json.dumps({'token': 'secret-webui'}))
        status = root / 'data/app/health/status.json'
        status.write_text(json.dumps({'qq': {'state': 'offline'}}))
        refreshes = []

        class FakeWebui(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
                if self.path == '/api/auth/login':
                    ok = body.get('hash') == hashlib.sha256(b'secret-webui.napcat').hexdigest()
                    reply = {'code': 0, 'data': {'Credential': 'cred'}} if ok else {'code': -1, 'message': 'token is invalid'}
                elif self.headers.get('Authorization') != 'Bearer cred':
                    self.send_response(401); self.end_headers(); return
                else:
                    refreshes.append(self.path); qr.write_bytes(b'new')
                    reply = {'code': 0, 'data': {'qrcodeurl': 'https://example.invalid/qr'}}
                data = json.dumps(reply).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)

        fake = console_mod.ThreadingHTTPServer(('127.0.0.1', 0), FakeWebui)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        try:
            self.console.settings.login_qr = qr
            self.console.napcat = console_mod.NapcatWebui(f'http://127.0.0.1:{fake.server_address[1]}', token_file)
            info = self.call('/api/overview')[1]['qqLogin']
            self.assertIsNotNone(info['qrUpdatedAt']); self.assertTrue(info['canRefresh'])
            self.assertEqual(refreshes, ['/api/QQLogin/RefreshQRcode'])
            self.call('/api/overview')                      # fresh QR: no second request
            self.assertEqual(len(refreshes), 1)
            self.assertEqual(self.call('/api/qq-login/refresh', 'POST')[0], 200)  # manual, but rate-limited
            self.assertEqual(len(refreshes), 1)
            self.console.qr_last_refresh = 0
            self.assertEqual(self.call('/api/qq-login/refresh', 'POST')[0], 200)
            self.assertEqual(len(refreshes), 2)
            token_file.write_text(json.dumps({'token': 'wrong'}))
            self.console.napcat.credential = None; self.console.qr_last_refresh = 0; os.utime(qr, (1, 1))
            info = self.call('/api/overview')[1]['qqLogin']
            self.assertIn('token is invalid', info['error']); self.assertIsNone(info['qrUpdatedAt'])
            status.write_text(json.dumps({'qq': {'state': 'online'}}))
            self.console.qr_last_refresh = 0
            self.assertIsNone(self.call('/api/overview')[1]['qqLogin']['qrUpdatedAt'])
            self.assertEqual(self.call('/api/qq-login/refresh', 'POST')[0], 409)
            self.assertEqual(len(refreshes), 2)
        finally:
            fake.shutdown(); fake.server_close()

    def test_token_file_is_private(self):
        os.environ.pop('FISH_CONSOLE_TOKEN', None)
        token, created = console_mod.load_token()
        self.assertTrue(created); self.assertGreaterEqual(len(token), 16)
        self.assertEqual(console_mod.TOKEN_PATH.stat().st_mode & 0o777, 0o600)
        self.assertEqual(console_mod.load_token(), (token, False))


if __name__ == '__main__':
    unittest.main()
