#!/usr/bin/env python3
"""Host-side web console: status overview, logs and whitelisted fishctl commands.

Runs on the deployment machine (outside the container) so it can call `fishctl`.
It never reads chat sessions, diaries, browser profiles or credentials; every
command and log line it returns has local secret values masked.
"""
import argparse
from collections import deque
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROJECT = Path(os.environ.get('FISH_PROJECT_ROOT', Path(__file__).resolve().parents[1])).resolve()
APP_DATA = PROJECT / 'data/app'
PAGE_PATH = PROJECT / 'console/index.html'
TOKEN_PATH = PROJECT / 'data/console/token'

LOG_COMPONENTS = ('dsh', 'activities', 'diary', 'tts', 'bilibili', 'xiaohongshu', 'speech-model', 'monitor')
CONTAINER_LOGS = ('fish', 'napcat', 'wechat')
MAX_LOG_LINES = 1000
MAX_JOB_OUTPUT = 256 * 1024
MAX_BODY = 4096

# id: (label, fishctl args, group, timeout seconds, mutating, confirm text)
ACTIONS = {
    'status':         ('容器与应用状态', ['status'], '查看', 120, False, ''),
    'access':         ('访问入口（不含口令）', ['access'], '查看', 30, False, ''),
    'bili-status':    ('B站浏览器状态', ['bili', 'status'], '查看', 120, False, ''),
    'xhs-status':     ('小红书浏览器状态', ['xhs', 'status'], '查看', 120, False, ''),
    'wechat-status':  ('微信桥状态', ['wechat', 'status'], '查看', 120, False, ''),
    'restart-fish':   ('重启 fish（重载配置与内部服务）', ['restart', 'fish'], '服务', 180, True, '重启 fish 容器，聊天会短暂中断。继续？'),
    'restart-napcat': ('重启 NapCat（QQ 协议端）', ['restart', 'napcat'], '服务', 180, True, '重启 NapCat，QQ 会短暂离线，可能需要重新确认登录。继续？'),
    'restart-all':    ('重启全部容器', ['restart'], '服务', 300, True, '重启全部容器。继续？'),
    'up':             ('构建/更新并重建容器', ['up'], '服务', 3600, True, '按当前源码重新构建镜像并重建容器，耗时可能较长。继续？'),
    'down':           ('停止全部服务（保留数据）', ['down'], '服务', 300, True, '停止全部服务，她将离线直到再次启动。继续？'),
    'wechat-pause':   ('暂停微信回复', ['wechat', 'pause'], '微信', 60, True, '暂停微信自动回复？'),
    'wechat-resume':  ('恢复微信回复', ['wechat', 'resume'], '微信', 60, True, '恢复微信自动回复？'),
}


def read_env(path):
    values = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return values
    for line in lines:
        if not line.strip() or line.lstrip().startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        try:
            parsed = shlex.split(value, comments=True)
        except ValueError:
            parsed = [value.strip()]
        values[key.strip()] = parsed[0] if parsed else ''
    return values


def read_json(path, limit=2_000_000):
    try:
        path = Path(path)
        if path.is_symlink() or path.stat().st_size > limit:
            return {}
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class Redactor:
    """Masks local secret values and common credential shapes in any text."""
    PATTERNS = [
        re.compile(r'sk-[A-Za-z0-9_\-]{12,}'),
        re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}'),
        re.compile(r'(?i)((?:token|password|passwd|secret|api[_-]?key)["\']?\s*[:=]\s*["\']?)[^\s"\'&,;]{6,}'),
    ]

    def __init__(self, env):
        self.values = sorted({v for k, v in env.items()
                              if any(w in k.upper() for w in ('KEY', 'TOKEN', 'PASSWORD', 'SECRET')) and len(v) >= 6},
                             key=len, reverse=True)

    def __call__(self, text):
        for value in self.values:
            text = text.replace(value, '***')
        text = self.PATTERNS[0].sub('sk-***', text)
        text = self.PATTERNS[1].sub(r'\1***', text)
        return self.PATTERNS[2].sub(r'\1***', text)


def tail_lines(path, lines, max_bytes=512 * 1024):
    path = Path(path)
    if path.is_symlink():
        return None
    try:
        with path.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - max_bytes))
            data = stream.read()
    except OSError:
        return None
    rows = data.decode('utf8', errors='replace').splitlines()
    if size > max_bytes and rows:
        rows = rows[1:]  # first line is probably cut in half
    return rows[-lines:]


def read_events(limit=80):
    rows = tail_lines(APP_DATA / 'health/events.jsonl', limit) or []
    events = []
    for line in rows:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            events.append({k: row.get(k) for k in ('at', 'component', 'state')})
    return events[::-1]


def config_summary():
    """Feature switches and counts only: no account numbers."""
    try:
        data = json.loads((PROJECT / 'data/fish.config.json').read_text())
    except (OSError, ValueError):
        return {'available': False}
    qq = data.get('qq') if isinstance(data.get('qq'), dict) else {}
    family = qq.get('family') if isinstance(qq.get('family'), dict) else {}
    return {
        'available': True,
        'botName': (data.get('bot') or {}).get('name'),
        'model': data.get('model'),
        'features': {k: bool(v) for k, v in (data.get('features') or {}).items()},
        'qq': {'accountSet': bool(qq.get('account')), 'family': {k: bool(v) for k, v in family.items()},
               'friends': len(qq.get('friends') or []), 'allowUsers': len(qq.get('allowUsers') or []),
               'allowGroups': len(qq.get('allowGroups') or []), 'proactiveGroupSet': bool(qq.get('proactiveGroup'))},
        'speech': {'voice': (data.get('speech') or {}).get('voice'), 'autoReply': bool((data.get('speech') or {}).get('autoReply'))},
    }


class Docker:
    def __init__(self):
        self.engine, self.checked = None, 0
        self.lock = threading.Lock()

    def prefix(self):
        with self.lock:
            if time.monotonic() - self.checked < 60:
                return self.engine
            self.checked = time.monotonic()
            self.engine = None
            for candidate in (['docker'], ['sudo', '-n', 'docker']):
                try:
                    if subprocess.run(candidate + ['info'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      timeout=10).returncode == 0:
                        self.engine = candidate
                        break
                except (OSError, subprocess.TimeoutExpired):
                    continue
            return self.engine

    def compose(self):
        engine = self.prefix()
        if not engine:
            return None
        return engine + ['compose', '--project-directory', str(PROJECT), '-f', str(PROJECT / 'compose.yaml')]

    def containers(self):
        command = self.compose()
        if not command:
            return {'available': False, 'items': []}
        try:
            out = subprocess.run(command + ['ps', '--all', '--format', 'json'], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return {'available': False, 'items': []}
        if out.returncode != 0:
            return {'available': False, 'items': [], 'error': out.stderr.strip()[-300:]}
        return {'available': True, 'items': parse_compose_ps(out.stdout)}


def parse_compose_ps(text):
    """`docker compose ps --format json` prints an array (old) or one object per line (new)."""
    text = text.strip()
    rows = []
    if not text:
        return rows
    try:
        value = json.loads(text)
        rows = value if isinstance(value, list) else [value]
    except ValueError:
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    keep = ('Service', 'Name', 'State', 'Status', 'Health', 'Image', 'RunningFor')
    return [{k: row.get(k) for k in keep} for row in rows if isinstance(row, dict)]


class Jobs:
    def __init__(self, redact, fishctl, limit=30):
        self.redact, self.fishctl = redact, fishctl
        self.items = {}
        self.order = deque(maxlen=limit)
        self.lock = threading.Lock()

    def busy(self):
        return next((j for j in self.items.values() if j['mutating'] and j['state'] == 'running'), None)

    def start(self, action_id):
        label, args, _group, timeout, mutating, _confirm = ACTIONS[action_id]
        with self.lock:
            current = self.busy()
            if mutating and current:
                return None, '已有控制命令在执行：' + current['label']
            job_id = secrets.token_hex(6)
            job = {'id': job_id, 'action': action_id, 'label': label, 'command': 'fishctl ' + ' '.join(args),
                   'state': 'running', 'startedAt': time.time(), 'endedAt': None, 'exitCode': None,
                   'mutating': mutating, 'output': ''}
            if len(self.order) == self.order.maxlen:
                self.items.pop(self.order[0], None)
            self.order.append(job_id)
            self.items[job_id] = job
        threading.Thread(target=self._run, args=(job, args, timeout), daemon=True).start()
        return job, None

    def _append(self, job, text):
        with self.lock:
            job['output'] = (job['output'] + self.redact(text))[-MAX_JOB_OUTPUT:]

    def _run(self, job, args, timeout):
        env = dict(os.environ, FISH_PROJECT_ROOT=str(PROJECT), NO_COLOR='1', COMPOSE_ANSI='never')
        try:
            process = subprocess.Popen(self.fishctl + args, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as error:
            self._append(job, f'无法启动命令：{error}\n')
            with self.lock:
                job.update(state='failed', endedAt=time.time(), exitCode=-1)
            return
        timer = threading.Timer(timeout, lambda: self._kill(process, job))
        timer.start()
        try:
            for raw in iter(process.stdout.readline, b''):
                self._append(job, raw.decode('utf8', errors='replace'))
            code = process.wait()
        finally:
            timer.cancel()
            process.stdout.close()
        with self.lock:
            if job['state'] == 'running':
                job['state'] = 'done' if code == 0 else 'failed'
            job.update(endedAt=time.time(), exitCode=code)

    def _kill(self, process, job):
        with self.lock:
            job['state'] = 'timeout'
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def public(self, job, with_output=True):
        with self.lock:
            row = {k: v for k, v in job.items() if with_output or k != 'output'}
        return row

    def list(self):
        with self.lock:
            ids = list(self.order)[::-1]
        return [self.public(self.items[i], with_output=False) for i in ids if i in self.items]


def load_token():
    env_token = os.environ.get('FISH_CONSOLE_TOKEN') or read_env(PROJECT / '.env').get('FISH_CONSOLE_TOKEN')
    if env_token:
        return env_token, False
    try:
        token = TOKEN_PATH.read_text().strip()
        if len(token) >= 16:
            return token, False
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(token + '\n')
    return token, True


def is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == 'localhost'


class Console:
    def __init__(self, *, token, bind, port, allowed_hosts=None, fishctl=None, docker=None):
        self.env = read_env(PROJECT / '.env')
        self.token, self.bind, self.port = token, bind, port
        self.redact = Redactor({**self.env, 'FISH_CONSOLE_TOKEN': token})
        self.docker = docker or Docker()
        self.jobs = Jobs(self.redact, fishctl or ['bash', str(PROJECT / 'fishctl')])
        hosts = set(allowed_hosts or [])
        if is_loopback(bind):
            hosts |= {f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}'}
        # Empty set on a public bind means any Host header; the token still guards every API.
        self.allowed_hosts = hosts

    def port_of(self, key, default):
        try:
            return int(self.env.get(key) or default)
        except ValueError:
            return int(default)

    def monitor_status(self):
        port = self.port_of('FISH_STATUS_PORT', 18180)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f'http://127.0.0.1:{port}/status', timeout=4) as response:
                value = json.loads(response.read(1_000_000))
                return {'reachable': True, 'status': value if isinstance(value, dict) else {}}
        except (OSError, ValueError, urllib.error.URLError):
            return {'reachable': False, 'status': read_json(APP_DATA / 'health/status.json')}

    def overview(self):
        runtime = read_json(APP_DATA / 'runtime.json')
        services = runtime.get('services') if isinstance(runtime.get('services'), dict) else {}
        links = [
            {'label': 'DSH 管理', 'port': self.port_of('FISH_WEB_PORT', 3080), 'path': '/'},
            {'label': 'QQ 登录 (NapCat)', 'port': self.port_of('NAPCAT_WEB_PORT', 6099), 'path': '/webui'},
            {'label': '运行状态页', 'port': self.port_of('FISH_STATUS_PORT', 18180), 'path': '/'},
            {'label': 'B站桌面', 'port': self.port_of('BILIBILI_WEB_PORT', 6082), 'path': '/'},
            {'label': '小红书桌面', 'port': self.port_of('XIAOHONGSHU_WEB_PORT', 6083), 'path': '/'},
            {'label': '微信桌面', 'port': self.port_of('WECHAT_WEB_PORT', 6081), 'path': '/'},
        ]
        return {
            'now': time.time(),
            'monitor': self.monitor_status(),
            'containers': self.docker.containers(),
            'supervisor': {'updatedAt': runtime.get('updatedAt'),
                           'services': {str(k): {'running': bool(v.get('running')), 'exitCode': v.get('exitCode')}
                                        for k, v in services.items() if isinstance(v, dict)}},
            'config': config_summary(),
            'events': read_events(),
            'links': links,
            'busy': (self.jobs.busy() or {}).get('label'),
        }

    def logs(self, source, lines):
        lines = max(10, min(MAX_LOG_LINES, lines))
        if source in LOG_COMPONENTS:
            rows = tail_lines(APP_DATA / 'logs' / (source + '.log'), lines)
            if rows is None:
                return {'source': source, 'available': False, 'lines': []}
        elif source.startswith('container:') and source.split(':', 1)[1] in CONTAINER_LOGS:
            command = self.docker.compose()
            if not command:
                return {'source': source, 'available': False, 'lines': [], 'error': 'Docker 不可用'}
            try:
                out = subprocess.run(command + ['logs', '--no-color', '--tail', str(lines), source.split(':', 1)[1]],
                                     capture_output=True, text=True, timeout=20)
                rows = (out.stdout + out.stderr).splitlines()[-lines:]
            except (OSError, subprocess.TimeoutExpired):
                return {'source': source, 'available': False, 'lines': []}
        else:
            raise KeyError(source)
        return {'source': source, 'available': True, 'lines': [self.redact(r) for r in rows]}

    def actions(self):
        return [{'id': k, 'label': v[0], 'command': 'fishctl ' + ' '.join(v[1]), 'group': v[2],
                 'mutating': v[4], 'confirm': v[5]} for k, v in ACTIONS.items()]


def make_handler(console):
    page_cache = {}

    def page():
        try:
            stat = PAGE_PATH.stat()
            if page_cache.get('mtime') != stat.st_mtime:
                page_cache.update(mtime=stat.st_mtime, data=PAGE_PATH.read_bytes())
            return page_cache['data']
        except OSError:
            return '<!doctype html><meta charset="utf-8"><p>缺少 console/index.html</p>'.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = 'FishConsole'
        sys_version = ''

        def log_message(self, *_args):
            pass

        def send(self, code, body, kind='application/json; charset=utf-8'):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            if kind.startswith('text/html'):
                self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                 "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def host_ok(self):
            return not console.allowed_hosts or self.headers.get('Host', '') in console.allowed_hosts

        def authorized(self):
            header = self.headers.get('Authorization', '')
            supplied = header[7:] if header.startswith('Bearer ') else ''
            return bool(supplied) and hmac.compare_digest(supplied.encode(), console.token.encode())

        def route(self, method):
            if not self.host_ok():
                return self.send(421, {'error': 'Host 不被允许'})
            url = urllib.parse.urlsplit(self.path)
            path, query = url.path, urllib.parse.parse_qs(url.query)
            if method == 'GET' and path in ('/', '/index.html'):
                return self.send(200, page(), 'text/html; charset=utf-8')
            if method == 'GET' and path == '/healthz':
                return self.send(200, {'ok': True})
            if not path.startswith('/api/'):
                return self.send(404, {'error': 'not found'})
            if not self.authorized():
                return self.send(401, {'error': '需要访问口令'})
            try:
                if method == 'GET' and path == '/api/overview':
                    return self.send(200, console.overview())
                if method == 'GET' and path == '/api/actions':
                    return self.send(200, {'actions': console.actions(), 'logs': list(LOG_COMPONENTS) + ['container:' + c for c in CONTAINER_LOGS]})
                if method == 'GET' and path == '/api/logs':
                    source = (query.get('source') or ['dsh'])[0]
                    try:
                        lines = int((query.get('lines') or ['200'])[0])
                    except ValueError:
                        lines = 200
                    try:
                        return self.send(200, console.logs(source, lines))
                    except KeyError:
                        return self.send(400, {'error': '未知日志来源'})
                if method == 'GET' and path == '/api/jobs':
                    return self.send(200, {'jobs': console.jobs.list()})
                if method == 'GET' and path.startswith('/api/jobs/'):
                    job = console.jobs.items.get(path.rsplit('/', 1)[1])
                    return self.send(200, console.jobs.public(job)) if job else self.send(404, {'error': '任务不存在'})
                if method == 'POST' and path.startswith('/api/actions/'):
                    action = path.rsplit('/', 1)[1]
                    if action not in ACTIONS:
                        return self.send(404, {'error': '未知命令'})
                    job, error = console.jobs.start(action)
                    return self.send(409, {'error': error}) if error else self.send(202, console.jobs.public(job))
            except Exception as error:  # keep the console alive; never echo internals
                return self.send(500, {'error': type(error).__name__})
            return self.send(404, {'error': 'not found'})

        def do_GET(self):
            self.route('GET')

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            if length > MAX_BODY:
                return self.send(413, {'error': 'too large'})
            if length:
                self.rfile.read(length)
            self.route('POST')

    return Handler


def main(argv=None):
    env = read_env(PROJECT / '.env')
    parser = argparse.ArgumentParser(description='BigFatFish 控制台：状态、日志与白名单管理命令')
    parser.add_argument('--bind', default=os.environ.get('FISH_CONSOLE_BIND') or env.get('FISH_CONSOLE_BIND') or '127.0.0.1')
    parser.add_argument('--port', type=int, default=int(os.environ.get('FISH_CONSOLE_PORT') or env.get('FISH_CONSOLE_PORT') or 18190))
    parser.add_argument('--allow-host', action='append', default=[],
                        help='公开监听时允许的 Host 头，例如 fish.example.com；可重复')
    parser.add_argument('--show-token', action='store_true', help='在本终端显示访问口令')
    args = parser.parse_args(argv)
    token, created = load_token()
    hosts = args.allow_host + [h for h in (os.environ.get('FISH_CONSOLE_ALLOWED_HOSTS') or env.get('FISH_CONSOLE_ALLOWED_HOSTS') or '').split(',') if h]
    console = Console(token=token, bind=args.bind, port=args.port, allowed_hosts=hosts)
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(console))
    server.daemon_threads = True
    shown = args.bind if ':' not in args.bind else f'[{args.bind}]'
    display = '127.0.0.1' if args.bind in ('0.0.0.0', '::') else shown
    print(f'BigFatFish 控制台：http://{display}:{args.port}/', flush=True)
    if not is_loopback(args.bind):
        print('注意：控制台监听在非回环地址，请务必放在 HTTPS 反向代理或防火墙之后。', flush=True)
    if created or args.show_token:
        print(f'访问口令（保存在 {TOKEN_PATH.relative_to(PROJECT)}）：{token}', flush=True)
        print(f'免输入打开：http://{display}:{args.port}/#token={token}', flush=True)
    else:
        print('访问口令见 data/console/token，或运行 bash fishctl console --show-token', flush=True)

    def stop(*_args):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == '__main__':
    sys.exit(main())
