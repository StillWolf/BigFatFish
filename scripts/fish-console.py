#!/usr/bin/env python3
"""Host-side web console: status overview, logs and whitelisted management commands.

Runs on the deployment machine (outside any container) so it can call `fishctl`
or the deployment's own restart scripts. It never reads chat sessions, diaries,
browser profiles or credentials; every command and log line it returns has local
secret values masked.

Two layouts are supported:
- docker (default): the compose layout created by install.sh; commands go through fishctl.
- native: processes started by hand on the host. Describe log files, process
  patterns and commands in the private data/console/console.json (see docs/console.md).
"""
import argparse
from collections import deque
import hashlib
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
CONFIG_PATH = Path(os.environ['FISH_CONSOLE_CONFIG']) if os.environ.get('FISH_CONSOLE_CONFIG') else None

LOG_COMPONENTS = {
    'dsh': '主模型 / QQ 桥 (dsh)', 'activities': '作息 (activities)', 'diary': '日记 (diary)', 'tts': '语音 (tts)',
    'bilibili': 'B站 (bilibili)', 'xiaohongshu': '小红书 (xiaohongshu)', 'speech-model': '语音模型下载', 'monitor': '状态监控',
}
CONTAINER_LOGS = ('fish', 'napcat', 'wechat')
DEFAULT_PROCESSES = [
    ('dsh', '主模型 / QQ 桥', 'dsh web'), ('napcat', 'NapCat / QQ', '/opt/QQ/qq'),
    ('activities', '作息', 'proactive-daemon.py'), ('diary', '日记', 'fish-diary.py'), ('tts', '语音', 'tts-server.py'),
    ('bilibili', 'B站', 'bilibili-runtime.py'), ('xiaohongshu', '小红书', 'xiaohongshu-runtime.py'),
    ('wechat', '微信', 'wechat-runtime.py'), ('monitor', '状态监控', 'fish-monitor.py'),
]
MAX_LOG_LINES = 1000
MAX_JOB_OUTPUT = 256 * 1024
MAX_BODY = 4096
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
DIARY_BOOKS = ('shared', 'private')
QR_MAX_AGE = 180
QR_REFRESH_AFTER = 90      # ask NapCat for a new QR once the current one is this old
QR_REFRESH_MIN_GAP = 60    # never ask more often than this
ID_RE = re.compile(r'^[a-z0-9][a-z0-9_.:-]{0,47}$')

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


def project_path(value):
    path = Path(value)
    return path if path.is_absolute() else PROJECT / path


class Settings:
    """Layout of the deployment; defaults describe the docker layout."""

    def __init__(self, mode, data_dir, logs, processes, actions, login_qr=None, diary=None, napcat=None):
        self.mode, self.data_dir, self.login_qr, self.napcat = mode, data_dir, login_qr, napcat
        self.diary = diary or {}
        self.logs = logs            # id -> {'label', 'path'} | {'label', 'container'}
        self.processes = processes  # [(id, label, match)]
        self.actions = actions      # id -> {'label', 'argv', 'group', 'timeout', 'mutating', 'confirm', 'command'}

    @classmethod
    def load(cls, fishctl):
        raw = read_json(CONFIG_PATH or PROJECT / 'data/console/console.json')
        mode = 'native' if raw.get('mode') == 'native' else 'docker'
        default_data = APP_DATA if mode == 'docker' or (APP_DATA / 'health').exists() else PROJECT / 'data'
        data_dir = project_path(raw['dataDir']) if isinstance(raw.get('dataDir'), str) else default_data
        if isinstance(raw.get('logs'), list):
            logs = {}
            for row in raw['logs']:
                if not (isinstance(row, dict) and ID_RE.match(str(row.get('id', '')))):
                    continue
                if isinstance(row.get('path'), str):
                    logs[row['id']] = {'label': str(row.get('label') or row['id']), 'path': project_path(row['path'])}
                elif len(str(row.get('process', ''))) >= 4:
                    # Follow whatever file the running process writes its stdout to.
                    logs[row['id']] = {'label': str(row.get('label') or row['id']), 'process': str(row['process'])}
        else:
            logs = {k: {'label': v, 'path': data_dir / 'logs' / (k + '.log')} for k, v in LOG_COMPONENTS.items()}
        if mode == 'docker':
            for name in CONTAINER_LOGS:
                logs['container:' + name] = {'label': '容器 · ' + name, 'container': name}
        processes = []
        for row in raw.get('processes') or ([] if mode == 'docker' else [dict(zip(('id', 'label', 'match'), p)) for p in DEFAULT_PROCESSES]):
            if isinstance(row, dict) and ID_RE.match(str(row.get('id', ''))) and len(str(row.get('match', ''))) >= 4:
                processes.append((row['id'], str(row.get('label') or row['id']), str(row['match'])))
        if isinstance(raw.get('actions'), list):
            actions = {}
            for row in raw['actions']:
                argv = row.get('argv') if isinstance(row, dict) else None
                if not (ID_RE.match(str(row.get('id', ''))) and isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
                    continue
                actions[row['id']] = {'label': str(row.get('label') or row['id']), 'argv': argv,
                                      'group': str(row.get('group') or '命令'), 'timeout': int(row.get('timeout') or 120),
                                      'mutating': bool(row.get('mutating', True)), 'confirm': str(row.get('confirm') or ''),
                                      'command': ' '.join(shlex.quote(a) for a in argv)}
        else:
            actions = {k: {'label': v[0], 'argv': fishctl + v[1], 'group': v[2], 'timeout': v[3], 'mutating': v[4],
                           'confirm': v[5], 'command': 'fishctl ' + ' '.join(v[1])} for k, v in ACTIONS.items()}
        login_qr = project_path(raw['qqLoginQr']) if isinstance(raw.get('qqLoginQr'), str) else None
        diary_raw = raw.get('diary') if isinstance(raw.get('diary'), dict) else {}
        defaults = ({'stateDir': 'data/app/diary-service', 'sharedDir': 'data/app/qq-bridge/diary-shared',
                     'privateDir': 'data/dsh/private/fish-private-diary'} if mode == 'docker' else
                    {'stateDir': 'data/diary-service', 'sharedDir': 'data/qq-bridge/diary-shared'})
        diary = {key: project_path(diary_raw[key] if isinstance(diary_raw.get(key), str) else defaults[key])
                 for key in ('stateDir', 'sharedDir', 'privateDir') if isinstance(diary_raw.get(key), str) or key in defaults}
        # The private book is written for the diary process itself; showing its text is an explicit opt-in.
        diary['privateReadable'] = diary_raw.get('privateReadable') is True
        webui = raw.get('napcatWebui') if isinstance(raw.get('napcatWebui'), dict) else {}
        napcat = None
        if isinstance(webui.get('url'), str) and isinstance(webui.get('tokenFile'), str):
            napcat = {'url': webui['url'].rstrip('/'), 'tokenFile': project_path(webui['tokenFile'])}
        return cls(mode, data_dir, logs, processes, actions, login_qr, diary, napcat)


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


def read_events(data_dir, limit=80):
    rows = tail_lines(Path(data_dir) / 'health/events.jsonl', limit) or []
    events = []
    for line in rows:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            events.append({k: row.get(k) for k in ('at', 'component', 'state')})
    return events[::-1]


def process_stdout(match, proc=Path('/proc')):
    """Regular file behind stdout of the oldest process whose command line contains `match`."""
    best = None
    try:
        entries = [p for p in proc.iterdir() if p.name.isdigit() and int(p.name) != os.getpid()]
    except OSError:
        return None
    for entry in entries:
        try:
            command = (entry / 'cmdline').read_bytes().replace(b'\0', b' ').decode('utf8', 'replace')
            if match not in command or 'fish-console' in command:
                continue
            stat = (entry / 'stat').read_text()
            started = int(stat[stat.rindex(')') + 2:].split()[19])
            target = Path(os.readlink(entry / 'fd/1'))
        except (OSError, ValueError, IndexError):
            continue
        if target.is_absolute() and target.is_file() and (best is None or started < best[0]):
            best = (started, target)
    return best[1] if best else None


def scan_processes(patterns, proc=Path('/proc')):
    """Match command lines against patterns; returns pid, uptime and memory only (never arguments)."""
    me = os.getpid()
    try:
        ticks = os.sysconf('SC_CLK_TCK')
        uptime = float((proc / 'uptime').read_text().split()[0])
    except (OSError, ValueError, IndexError):
        ticks, uptime = 100, None
    found = {pid: [] for pid, _label, _match in patterns}
    try:
        entries = [p for p in proc.iterdir() if p.name.isdigit() and int(p.name) != me]
    except OSError:
        entries = []
    for entry in entries:
        try:
            command = (entry / 'cmdline').read_bytes().replace(b'\0', b' ').decode('utf8', 'replace').strip()
            if not command or 'fish-console' in command:
                continue
            matches = [pid for pid, _label, match in patterns if match in command]
            if not matches:
                continue
            stat = (entry / 'stat').read_text()
            fields = stat[stat.rindex(')') + 2:].split()
            started = int(fields[19]) / ticks
            rss = int(fields[21]) * os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError, IndexError):
            continue
        for pid in matches:
            found[pid].append({'pid': int(entry.name), 'started': started, 'rss': rss})
    rows = []
    for pid, label, _match in patterns:
        items = found[pid]
        first = min(items, key=lambda x: x['started']) if items else None
        rows.append({'id': pid, 'label': label, 'running': bool(items), 'count': len(items),
                     'pid': first['pid'] if first else None,
                     'uptimeSeconds': round(uptime - first['started']) if first and uptime else None,
                     'rssMB': round(sum(x['rss'] for x in items) / 1048576) if items else None})
    return rows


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
    def __init__(self, redact, actions, limit=30):
        self.redact, self.actions = redact, actions
        self.items = {}
        self.order = deque(maxlen=limit)
        self.lock = threading.Lock()

    def busy(self):
        return next((j for j in self.items.values() if j['mutating'] and j['state'] == 'running'), None)

    def start(self, action_id):
        action = self.actions[action_id]
        with self.lock:
            current = self.busy()
            if action['mutating'] and current:
                return None, '已有控制命令在执行：' + current['label']
            job_id = secrets.token_hex(6)
            job = {'id': job_id, 'action': action_id, 'label': action['label'], 'command': action['command'],
                   'state': 'running', 'startedAt': time.time(), 'endedAt': None, 'exitCode': None,
                   'mutating': action['mutating'], 'output': ''}
            if len(self.order) == self.order.maxlen:
                self.items.pop(self.order[0], None)
            self.order.append(job_id)
            self.items[job_id] = job
        threading.Thread(target=self._run, args=(job, action['argv'], action['timeout']), daemon=True).start()
        return job, None

    def _append(self, job, text):
        with self.lock:
            job['output'] = (job['output'] + self.redact(text))[-MAX_JOB_OUTPUT:]

    def _run(self, job, argv, timeout):
        env = dict(os.environ, FISH_PROJECT_ROOT=str(PROJECT), NO_COLOR='1', COMPOSE_ANSI='never')
        try:
            process = subprocess.Popen(argv, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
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

    def get(self, job_id):
        with self.lock:
            job = self.items.get(job_id)
            return dict(job) if job else None

    def list(self):
        with self.lock:
            return [{k: v for k, v in self.items[i].items() if k != 'output'} for i in list(self.order)[::-1] if i in self.items]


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


class NapcatWebui:
    """Minimal client for NapCat's WebUI login API: read login status and ask for a fresh QR.

    It never logs in a QQ account; a new QR only becomes a login once someone scans and confirms it.
    """

    def __init__(self, url, token_file):
        self.url, self.token_file = url, Path(token_file)
        self.credential = None
        self.lock = threading.Lock()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, path, body=None, timeout=15):
        headers = {'Content-Type': 'application/json'}
        if self.credential:
            headers['Authorization'] = 'Bearer ' + self.credential
        request = urllib.request.Request(self.url + '/api' + path, data=json.dumps(body or {}).encode(), headers=headers)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.status, json.loads(response.read(1_000_000) or b'{}')
        except urllib.error.HTTPError as error:
            with error:
                try:
                    return error.code, json.loads(error.read(100_000) or b'{}')
                except ValueError:
                    return error.code, {}

    def _login(self):
        token = json.loads(self.token_file.read_text()).get('token') or ''
        digest = hashlib.sha256((token + '.napcat').encode()).hexdigest()
        self.credential = None
        status, body = self._post('/auth/login', {'hash': digest})
        self.credential = (body.get('data') or {}).get('Credential') if status == 200 and body.get('code') == 0 else None
        if not self.credential:
            raise RuntimeError('NapCat WebUI 登录失败：' + str(body.get('message') or status))

    def call(self, path, timeout=15):
        with self.lock:
            if not self.credential:
                self._login()
            status, body = self._post(path, timeout=timeout)
            if status == 401:  # credential expired: sign in again once
                self._login()
                status, body = self._post(path, timeout=timeout)
        if status != 200 or body.get('code') != 0:
            raise RuntimeError(str(body.get('message') or f'HTTP {status}'))
        return body.get('data') or {}

    def status(self):
        data = self.call('/QQLogin/CheckLoginStatus', timeout=8)
        return {k: data.get(k) for k in ('isLogin', 'loginPhase', 'loginError')}

    def refresh_qr(self):
        data = self.call('/QQLogin/RefreshQRcode', timeout=20)
        return bool(data.get('qrcodeurl')) or bool(data.get('restarting'))


class Console:
    def __init__(self, *, token, bind, port, allowed_hosts=None, fishctl=None, docker=None, settings=None):
        self.env = read_env(PROJECT / '.env')
        self.token, self.bind, self.port = token, bind, port
        self.settings = settings or Settings.load(fishctl or ['bash', str(PROJECT / 'fishctl')])
        self.redact = Redactor({**os.environ, **self.env, 'FISH_CONSOLE_TOKEN': token})
        self.docker = docker or Docker()
        self.jobs = Jobs(self.redact, self.settings.actions)
        napcat = self.settings.napcat
        self.napcat = NapcatWebui(napcat['url'], napcat['tokenFile']) if napcat else None
        self.qr_lock = threading.Lock()
        self.qr_last_refresh = 0.0
        self.qr_error = ''
        hosts = set(allowed_hosts or [])
        if is_loopback(bind):
            hosts |= {f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}'}
        # Empty set on a public bind means any Host header; the token still guards every API.
        self.allowed_hosts = hosts

    def port_of(self, key, default):
        try:
            return int(os.environ.get(key) or self.env.get(key) or default)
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
            return {'reachable': False, 'status': read_json(self.settings.data_dir / 'health/status.json')}

    def login_qr(self):
        """NapCat's current login QR image, only while it is fresh (NapCat renews it about every 2 minutes)."""
        path = self.settings.login_qr
        try:
            if path and not path.is_symlink():
                stat = path.stat()
                if stat.st_size < 2_000_000 and time.time() - stat.st_mtime < QR_MAX_AGE:
                    return path, stat.st_mtime
        except OSError:
            pass
        return None, None

    def diary_index(self, limit=120):
        """Write records for both books; metadata only, never diary text."""
        diary = self.settings.diary
        state = diary.get('stateDir')
        days = {}
        if state and state.is_dir():
            for path in state.glob('????-??-??-*.json'):
                day, _, book = path.stem.rpartition('-')
                if not DATE_RE.match(day) or book not in DIARY_BOOKS:
                    continue
                row = read_json(path, limit=100_000)
                days.setdefault(day, {})[book] = {k: row.get(k) for k in ('stage', 'characters', 'factCount', 'writtenAt')}
        for book, key in (('shared', 'sharedDir'), ('private', 'privateDir')):
            root = diary.get(key)
            if root and root.is_dir():
                try:
                    for path in root.glob('????-??-??.md'):
                        if DATE_RE.match(path.stem):
                            days.setdefault(path.stem, {}).setdefault(book, {})['exists'] = True
                except OSError:
                    pass
        runtime = read_json(state / 'runtime.json') if state else {}
        return {
            'configured': bool(state),
            'service': {k: runtime.get(k) for k in ('updatedAt', 'nextScheduledAt', 'sendsMessages')},
            'privateReadable': diary.get('privateReadable', False),
            'days': [{'date': d, **days[d]} for d in sorted(days, reverse=True)[:limit]],
        }

    def diary_entry(self, book, day):
        if book not in DIARY_BOOKS or not DATE_RE.match(day):
            raise KeyError(book)
        if book == 'private' and not self.settings.diary.get('privateReadable'):
            raise PermissionError(book)
        root = self.settings.diary.get('sharedDir' if book == 'shared' else 'privateDir')
        path = root / (day + '.md') if root else None
        if not path or path.is_symlink() or not path.is_file() or path.stat().st_size > 512_000:
            return None
        text = path.read_text(encoding='utf8', errors='replace')
        first, _, rest = text.partition('\n')
        title = first[2:].strip() if first.startswith('# ') else ''
        return {'date': day, 'book': book, 'title': title, 'text': (rest if title else text).strip()}

    def ensure_fresh_qr(self, force=False):
        """While QQ is offline and someone is looking, keep NapCat's login QR current.

        NapCat stops renewing the QR on its own after a few hours without a scan, so the
        console asks for a new one when the current file is old. Rate-limited; never logs in.
        """
        if not self.napcat or not self.settings.login_qr:
            return
        _, mtime = self.login_qr()
        now = time.time()
        stale = mtime is None or now - mtime > QR_REFRESH_AFTER
        gap = 15 if force else QR_REFRESH_MIN_GAP
        if not (force or stale) or now - self.qr_last_refresh < gap or not self.qr_lock.acquire(blocking=False):
            return
        try:
            self.qr_last_refresh = now
            self.napcat.refresh_qr()
            self.qr_error = ''
            for _ in range(20):  # NapCat writes the PNG a moment after answering
                if (self.login_qr()[1] or 0) > now - 1:
                    break
                time.sleep(0.25)
        except (OSError, ValueError, RuntimeError, urllib.error.URLError) as error:
            self.qr_error = str(error)[:200] or type(error).__name__
        finally:
            self.qr_lock.release()

    def qq_login_info(self, qq_state):
        if qq_state == 'online':
            return {'qrUpdatedAt': None, 'canRefresh': False}
        if qq_state == 'offline':
            self.ensure_fresh_qr()
        return {'qrUpdatedAt': self.login_qr()[1], 'canRefresh': bool(self.napcat and self.settings.login_qr),
                'error': self.qr_error or None}

    def overview(self):
        native = self.settings.mode == 'native'
        monitor = self.monitor_status()
        runtime = {} if native else read_json(self.settings.data_dir / 'runtime.json')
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
            'mode': self.settings.mode,
            'monitor': monitor,
            'containers': {'available': False, 'items': []} if native else self.docker.containers(),
            'supervisor': {'updatedAt': runtime.get('updatedAt'),
                           'services': {str(k): {'running': bool(v.get('running')), 'exitCode': v.get('exitCode')}
                                        for k, v in services.items() if isinstance(v, dict)}},
            'processes': scan_processes(self.settings.processes) if self.settings.processes else [],
            'config': config_summary(),
            'events': read_events(self.settings.data_dir),
            'links': links,
            'busy': (self.jobs.busy() or {}).get('label'),
            # Once QQ is back online the last QR is meaningless; stop offering it.
            'qqLogin': self.qq_login_info((monitor['status'].get('qq') or {}).get('state')),
        }

    def logs(self, source, lines):
        lines = max(10, min(MAX_LOG_LINES, lines))
        entry = self.settings.logs[source]  # KeyError for unknown sources
        if 'process' in entry:
            path = process_stdout(entry['process'])
            rows = tail_lines(path, lines) if path else None
            if rows is None:
                return {'source': source, 'available': False, 'lines': [], 'error': '进程未运行或输出不是文件'}
            return {'source': source, 'available': True, 'file': path.name, 'lines': [self.redact(r) for r in rows]}
        if 'path' in entry:
            rows = tail_lines(entry['path'], lines)
            if rows is None:
                return {'source': source, 'available': False, 'lines': []}
        else:
            command = self.docker.compose()
            if not command:
                return {'source': source, 'available': False, 'lines': [], 'error': 'Docker 不可用'}
            try:
                out = subprocess.run(command + ['logs', '--no-color', '--tail', str(lines), entry['container']],
                                     capture_output=True, text=True, timeout=20)
                rows = (out.stdout + out.stderr).splitlines()[-lines:]
            except (OSError, subprocess.TimeoutExpired):
                return {'source': source, 'available': False, 'lines': []}
        return {'source': source, 'available': True, 'lines': [self.redact(r) for r in rows]}

    def meta(self):
        return {'mode': self.settings.mode,
                'actions': [{'id': k, 'label': v['label'], 'command': v['command'], 'group': v['group'],
                             'mutating': v['mutating'], 'confirm': v['confirm']} for k, v in self.settings.actions.items()],
                'logs': [{'id': k, 'label': v['label']} for k, v in self.settings.logs.items()]}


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
                                 "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'")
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
                    return self.send(200, console.meta())
                if method == 'GET' and path == '/api/logs':
                    source = (query.get('source') or [''])[0]
                    try:
                        lines = int((query.get('lines') or ['200'])[0])
                    except ValueError:
                        lines = 200
                    try:
                        return self.send(200, console.logs(source, lines))
                    except KeyError:
                        return self.send(400, {'error': '未知日志来源'})
                if method == 'POST' and path == '/api/qq-login/refresh':
                    qq = (console.monitor_status()['status'].get('qq') or {}).get('state')
                    if qq == 'online':
                        return self.send(409, {'error': 'QQ 已在线，不需要扫码'})
                    if not console.napcat:
                        return self.send(404, {'error': '没有配置 NapCat WebUI'})
                    console.ensure_fresh_qr(force=True)
                    return self.send(200, console.qq_login_info(qq))
                if method == 'GET' and path == '/api/qq-login-qr':
                    qq = (console.monitor_status()['status'].get('qq') or {}).get('state')
                    qr, _ = (None, None) if qq == 'online' else console.login_qr()
                    return self.send(200, qr.read_bytes(), 'image/png') if qr else self.send(404, {'error': '当前没有有效的登录二维码'})
                if method == 'GET' and path == '/api/diary':
                    return self.send(200, console.diary_index())
                if method == 'GET' and path.startswith('/api/diary/'):
                    parts = path.split('/')
                    try:
                        entry = console.diary_entry(*parts[3:5]) if len(parts) == 5 else None
                    except KeyError:
                        return self.send(400, {'error': '日期或日记本不正确'})
                    except PermissionError:
                        return self.send(403, {'error': '私密本不在控制台展示正文'})
                    return self.send(200, entry) if entry else self.send(404, {'error': '这天没有这本日记'})
                if method == 'GET' and path == '/api/jobs':
                    return self.send(200, {'jobs': console.jobs.list()})
                if method == 'GET' and path.startswith('/api/jobs/'):
                    job = console.jobs.get(path.rsplit('/', 1)[1])
                    return self.send(200, job) if job else self.send(404, {'error': '任务不存在'})
                if method == 'POST' and path.startswith('/api/actions/'):
                    action = path.rsplit('/', 1)[1]
                    if action not in console.settings.actions:
                        return self.send(404, {'error': '未知命令'})
                    job, error = console.jobs.start(action)
                    return self.send(409, {'error': error}) if error else self.send(202, job)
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
                        help='经反向代理访问时允许的 Host 头，例如 fish.example.com；可重复')
    parser.add_argument('--show-token', action='store_true', help='在本终端显示访问口令')
    args = parser.parse_args(argv)
    token, created = load_token()
    hosts = args.allow_host + [h for h in (os.environ.get('FISH_CONSOLE_ALLOWED_HOSTS') or env.get('FISH_CONSOLE_ALLOWED_HOSTS') or '').split(',') if h]
    console = Console(token=token, bind=args.bind, port=args.port, allowed_hosts=hosts)
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(console))
    server.daemon_threads = True
    shown = args.bind if ':' not in args.bind else f'[{args.bind}]'
    display = '127.0.0.1' if args.bind in ('0.0.0.0', '::') else shown
    print(f'BigFatFish 控制台（{console.settings.mode}）：http://{display}:{args.port}/', flush=True)
    if not is_loopback(args.bind):
        print('注意：控制台监听在非回环地址，请务必放在 HTTPS 反向代理或防火墙之后。', flush=True)
    if created or args.show_token:
        print(f'访问口令（保存在 {TOKEN_PATH}）：{token}', flush=True)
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
