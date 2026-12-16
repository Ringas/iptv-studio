"""非 HTTP(S) 与 HTTP-TS 网页试播中继的隔离回归。"""
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import service
import webplay

FF = os.getenv('FFMPEG_BIN') or shutil.which('ffmpeg')


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class FakeHandler:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.status = None
        self.response_headers = {}
        self._body = io.BytesIO()
        self.close_connection = False

    @property
    def wfile(self):
        return self._body

    def body(self):
        return self._body.getvalue()

    def send(self, code, body, ctype):
        self.status = code
        self.response_headers['Content-Type'] = ctype
        self._body.write(body.encode() if isinstance(body, str) else body)

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        return None


def relay_check():
    if not FF:
        print('SKIP: 本机无 FFmpeg，跳过真实 UDP 网页试播中继。')
        return
    port = free_port()
    address = f'udp://127.0.0.1:{port}'
    producer = subprocess.Popen([
        FF, '-v', 'error', '-re', '-f', 'lavfi',
        '-i', 'testsrc2=size=1280x720:rate=25',
        '-c:v', 'mpeg2video', '-b:v', '2M', '-f', 'mpegts',
        f'udp://127.0.0.1:{port}'
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1)
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(service, 'DATA', Path(folder)), \
             patch.dict(os.environ, {'FFMPEG_BIN': FF}):
            result = webplay.new_session({'url': address, 'channel': '测试频道', 'line_name': '线路1'})
            key = result['session']
            try:
                assert result['kind'] == 'hls', result
                query = parse_qs(urlsplit(result['url']).query)
                playlist = FakeHandler()
                webplay.serve(playlist, query)
                assert playlist.status == 200, playlist.status
                text = playlist.body().decode('utf-8', 'replace')
                assert '#EXTM3U' in text and '/api/play-media' in text, text[:500]
                resources = re.findall(r'/api/play-media\?session=[^&\s"]+&resource=([0-9a-f]+)', text)
                assert resources, text[:500]
                segment_query = {'session': [key], 'resource': [resources[0]]}
                segment = FakeHandler()
                webplay.serve(segment, segment_query)
                assert segment.status == 200, segment.status
                assert segment.body()[:1] == b'\x47', segment.body()[:16]
                ranged = FakeHandler({'Range': 'bytes=0-99'})
                webplay.serve(ranged, segment_query)
                assert ranged.status == 206, ranged.status
                assert len(ranged.body()) == 100, len(ranged.body())
                state = webplay.sessions[key]
                process = state['relay_process']
                directory = Path(state['relay_dir'])
                assert process.poll() is None
            finally:
                webplay.close_session(key)
            assert webplay.sessions.get(key) is None
            assert process.poll() is not None
            assert not directory.exists()
    finally:
        producer.terminate()
        try:
            producer.wait(3)
        except subprocess.TimeoutExpired:
            producer.kill()


def flv_relay_check():
    if not FF:
        print('SKIP: 本机无 FFmpeg，跳过真实 HTTP-FLV 网页试播中继。')
        return
    seen = []

    class FlvHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('User-Agent', ''),
                         self.headers.get('Referer', ''), self.headers.get('Origin', '')))
            if not self.path.startswith('/live/stream.flv'):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'video/x-flv')
            self.end_headers()
            producer = subprocess.Popen([
                FF, '-v', 'error', '-re', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
                '-re', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=60',
                '-t', '60', '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
                '-pix_fmt', 'yuv420p', '-b:v', '1200k', '-maxrate', '1200k', '-bufsize', '2400k',
                '-g', '50', '-c:a', 'aac', '-b:a', '64k', '-f', 'flv', 'pipe:1'
            ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                while True:
                    chunk = producer.stdout.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if producer.poll() is None:
                    producer.terminate()
                    try:
                        producer.wait(2)
                    except subprocess.TimeoutExpired:
                        producer.kill()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), FlvHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}/live/stream.flv?token=ok'
    try:
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(service, 'DATA', Path(folder)), \
             patch.dict(os.environ, {'FFMPEG_BIN': FF}):
            options = ['#EXTVLCOPT:http-user-agent=StudioPlay/1.0',
                       '#EXTVLCOPT:http-referer=https://ref.example/live',
                       '#EXTVLCOPT:http-origin=https://ref.example']
            result = webplay.new_session({'url': url, 'channel': 'FLV测试',
                                          'line_name': '线路1', 'options': options})
            key = result['session']
            try:
                assert result['kind'] == 'hls', result
                query = parse_qs(urlsplit(result['url']).query)
                playlist = FakeHandler()
                webplay.serve(playlist, query)
                assert playlist.status == 200, playlist.status
                text = playlist.body().decode('utf-8', 'replace')
                assert '#EXTM3U' in text and '/api/play-media' in text, text[:500]
                resources = re.findall(r'/api/play-media\?session=[^&\s"]+&resource=([0-9a-f]+)', text)
                assert resources, text[:500]
                segment = FakeHandler()
                webplay.serve(segment, {'session': [key], 'resource': [resources[0]]})
                assert segment.status == 200, segment.status
                assert segment.body()[:1] == b'\x47', segment.body()[:16]
                state = webplay.sessions[key]
                process = state['relay_process']
                directory = Path(state['relay_dir'])
                assert process.poll() is None
            finally:
                webplay.close_session(key)
            assert webplay.sessions.get(key) is None
            assert process.poll() is not None
            assert not directory.exists()
            relayed = [row for row in seen if row[1] == 'StudioPlay/1.0'
                       and row[2] == 'https://ref.example/live'
                       and row[3] == 'https://ref.example']
            assert len(relayed) >= 2, seen
    finally:
        server.shutdown()
        server.server_close()


def http_ts_dispatch():
    packet = b'\x47' + b'\x00' * 187
    with patch.object(service, 'fetch', return_value=(packet * 2, 'http://example.invalid/udp/239.0.0.1:5004')):
        assert service.looks_like_ts('http://example.invalid/udp/239.0.0.1:5004')
    with patch.object(service, 'fetch', return_value=(b'#EXTM3U\n#EXTINF:2,\na.ts\n', 'http://example.invalid/live.m3u8')):
        assert not service.looks_like_ts('http://example.invalid/live.m3u8')

    class Dummy:
        calls = []
        def __init__(self, args, **kwargs):
            self.calls = []
            Dummy.calls.append(args)
            self.stdout = io.StringIO(json.dumps({'status': '保留', 'quality': '流畅', 'note': [], 'evidence': {}}) + '\n')
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def wait(self): return 0
        def poll(self): return 0
        def kill(self): return None

    state = {'stop_line': False, 'stop_queue': False, 'active_lines': {}, 'probe_policy': service.DEFAULT}
    with patch.object(service, 'looks_like_ts', return_value=True), \
         patch.object(service.subprocess, 'Popen', Dummy), \
         patch.dict(service.job, state):
        service.probe('http://example.invalid/udp/239.0.0.1:5004', 'quick', [])
    assert Dummy.calls[-1][1].endswith('transport_probe.mjs'), Dummy.calls[-1]


def main():
    relay_check()
    flv_relay_check()
    http_ts_dispatch()
    print('PASS: HTTP-TS/HTTP-FLV 分流正确；UDP 与 FLV 中继输出可播放 HLS，分片与 Range 正常，请求头透传，会话关闭清理进程和目录。')


if __name__ == '__main__':
    main()
