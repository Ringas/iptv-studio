"""Named HTTP(S) HLS relays for published non-HLS routes."""
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import service
import webplay
from diagnostics import event

relays = {}
lock = threading.RLock()
IDLE_SECONDS = 120
SWEEP_INTERVAL = 5
_last_sweep = 0
try:
    MAX_RELAYS = max(1, int(os.getenv('IPTV_MAX_RELAY_SESSIONS', '4')))
except ValueError:
    MAX_RELAYS = 4


RAW_STREAM_FORMATS = ('ts', 'flv')


def entry_serves_raw_stream(test):
    """Whether a probe recorded that this HTTP(S) entry returned raw TS/FLV bytes.

    Such a URL may have no .ts/.flv suffix (for example /live/channel?id=1), so
    the rewrite decision has to use the detection record instead of the path.
    """
    if not isinstance(test, dict):
        return False
    records = [test]
    attempt = test.get('last_attempt')
    if isinstance(attempt, dict):
        records.append(attempt)
    for record in records:
        if str(record.get('entry_format') or '').lower() in RAW_STREAM_FORMATS:
            return True
        if str(record.get('format') or '').lower() in RAW_STREAM_FORMATS:
            return True
        # Results stored before entry_format existed: HTTP(S) entries only reach
        # the transport probe when the playlist address itself served raw media.
        if str(record.get('transport') or '').lower() in ('http', 'https'):
            return True
    return False


def needs_relay(url, test=None):
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ('http', 'https'):
        return True
    path = parsed.path.lower()
    if '/udp/' in path or '/rtp/' in path or path.endswith('.ts') or path.endswith('.flv'):
        return True
    return entry_serves_raw_stream(test)


def _sweep_locked():
    global _last_sweep
    now = time.monotonic()
    if now - _last_sweep < SWEEP_INTERVAL:
        return
    _last_sweep = now
    for name in list(relays):
        if now - relays[name]['last'] > IDLE_SECONDS:
            _close_locked(name)


def _close_locked(name):
    item = relays.pop(name, None)
    if not item:
        return
    process = item.get('process')
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    directory = item.get('directory')
    if directory:
        shutil.rmtree(directory, ignore_errors=True)
    event('relay.stopped', '已停止空闲或失效的中继', channel=item.get('channel', ''), relay_id=name)


def close(name):
    with lock:
        _close_locked(name)


def close_all():
    with lock:
        for name in list(relays):
            _close_locked(name)


def active():
    with lock:
        return {name: dict(process=item.get('process'), last=item.get('last'), url=item.get('url')) for name, item in relays.items()}


def ensure(name, url, channel='', options=None):
    if not re.fullmatch(r'[0-9a-f]{12}', name):
        raise ValueError('中继标识无效')
    with lock:
        _sweep_locked()
        item = relays.get(name)
        pending = None
        if item and item.get('process') is not None and item['process'].poll() is None:
            if item.get('ready'):
                item['last'] = time.monotonic()
                return item
            pending = item
        else:
            if item:
                _close_locked(name)
            if len(relays) >= MAX_RELAYS:
                raise ValueError('正在转发的频道过多，请稍后再试')
            root = Path(service.DATA) / 'relay'
            root.mkdir(parents=True, exist_ok=True)
            directory = Path(tempfile.mkdtemp(prefix=name+'-', dir=root))
            item = dict(id=name, url=url, channel=channel, directory=directory,
                        playlist=None, process=None, ready=False, last=time.monotonic())
            relays[name] = item
    if pending is not None:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            with lock:
                if pending.get('ready') or pending.get('process') is None:
                    break
            time.sleep(0.05)
        with lock:
            if pending.get('ready'):
                pending['last'] = time.monotonic()
                return pending
            _close_locked(name)
        raise ValueError('中继启动未完成，请重试')
    try:
        args, playlist = webplay.relay_args(url, directory, webplay.playback_headers(options or [])[1])
        process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        with lock:
            item['process'] = process
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if process.poll() is not None:
                tail = process.stderr.read(4000).decode('utf-8', errors='replace') if process.stderr else ''
                raise ValueError('直播转发提前结束' + ('：'+tail.strip()[-300:] if tail.strip() else ''))
            if playlist.exists():
                text = playlist.read_text(encoding='utf-8', errors='replace')
                if '#EXTINF' in text:
                    break
            time.sleep(0.1)
        else:
            raise ValueError('等待直播数据超时，请检查上游是否可访问')
        with lock:
            item['playlist'] = playlist
            item['ready'] = True
            item['last'] = time.monotonic()
        event('relay.started', '命名 HLS 中继已启动', channel=channel, relay_id=name)
        return item
    except Exception:
        close(name)
        raise


def rewrite_playlist(name, text, base):
    prefix = base.rstrip('/') + '/relay/' + name + '/'
    lines = []
    for line in text.splitlines():
        value = line.strip()
        if value.startswith('#'):
            value = re.sub(r'URI="([^"]+)"', lambda m: 'URI="'+prefix+quote(os.path.basename(m.group(1)))+'"', value)
        elif value:
            value = prefix + quote(os.path.basename(value))
        lines.append(value)
    return '\n'.join(lines) + '\n'


def playlist(name, base):
    with lock:
        item = relays.get(name)
        if not item:
            raise ValueError('中继尚未启动')
        item['last'] = time.monotonic()
        process = item.get('process')
        playlist_path = item.get('playlist')
    if process is None or process.poll() is not None or not playlist_path:
        raise ValueError('中继已停止，请重新请求')
    return rewrite_playlist(name, playlist_path.read_text(encoding='utf-8', errors='replace'), base)


def segment_path(name, filename):
    if not re.fullmatch(r'seg-\d+\.ts', filename):
        raise ValueError('无效的分片名称')
    with lock:
        item = relays.get(name)
        if not item:
            raise ValueError('中继尚未启动')
        item['last'] = time.monotonic()
        directory = item['directory']
    path = directory / filename
    if not path.is_file():
        raise FileNotFoundError('分片已更新，请重新请求清单')
    return path, item


def session_stub(item):
    return {'id': item['id'], 'channel': item.get('channel', ''), 'line_name': '',
            'media_requests': 0, 'media_completed': 0, 'resources': {}}
