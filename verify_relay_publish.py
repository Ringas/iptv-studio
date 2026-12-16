"""命名 HLS 中继发布的隔离回归。"""
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import app
import relay
import service
from diagnostics import route_id

FF = os.getenv('FFMPEG_BIN') or shutil.which('ffmpeg')
NAME = 'a' * 12


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def classification():
    assert relay.needs_relay('udp://239.1.1.1:5004')
    assert relay.needs_relay('rtsp://example.invalid/live')
    assert relay.needs_relay('http://192.168.1.1:4022/udp/239.1.1.1:5004')
    assert relay.needs_relay('http://example.invalid/live/stream.flv')
    assert relay.needs_relay('https://example.invalid/live/stream.FLV?token=1')
    assert not relay.needs_relay('http://example.invalid/live.m3u8')
    assert not relay.needs_relay('http://example.invalid/live/stream')
    # Suffix-less entries are classified by the stored probe result.
    assert relay.needs_relay('http://example.invalid/live/stream', {'entry_format': 'flv'})
    assert relay.needs_relay('http://example.invalid/live/stream', {'entry_format': 'TS'})
    assert relay.needs_relay('http://example.invalid/live/stream', {'format': 'flv'})
    assert relay.needs_relay('http://example.invalid/live/stream', {'transport': 'http'})
    assert relay.needs_relay('http://example.invalid/live/stream', {'last_attempt': {'entry_format': 'flv'}})
    assert relay.needs_relay('http://example.invalid/live/stream', {'last_attempt': {'transport': 'https'}})
    assert not relay.needs_relay('http://example.invalid/live/stream', {})
    assert not relay.needs_relay('http://example.invalid/live.m3u8', {'quality': '流畅', 'method': 'quick', 'status': '保留'})
    assert not relay.needs_relay('http://example.invalid/live.m3u8', None)
    assert 'relay_publish' in service.DEFAULT and service.DEFAULT['relay_publish'] is False
    body = relay.rewrite_playlist(NAME, '#EXTM3U\n#EXTINF:2,\nseg-00001.ts\n', 'http://example.com')
    assert f'/relay/{NAME}/seg-00001.ts' in body, body


def relay_flow():
    if not FF:
        print('SKIP: 本机无 FFmpeg，跳过真实命名中继启动。')
        return
    port = free_port()
    url = f'udp://127.0.0.1:{port}'
    producer = subprocess.Popen([
        FF, '-v', 'error', '-re', '-f', 'lavfi',
        '-i', 'testsrc2=size=1280x720:rate=25',
        '-c:v', 'mpeg2video', '-b:v', '2M', '-f', 'mpegts',
        f'udp://127.0.0.1:{port}'
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    relay.close_all()
    try:
        time.sleep(1)
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(service, 'DATA', Path(folder)), \
             patch.dict(os.environ, {'FFMPEG_BIN': FF}):
            item = relay.ensure(NAME, url, '测试频道')
            try:
                body = relay.playlist(NAME, 'http://example.com')
                assert '#EXTM3U' in body and f'/relay/{NAME}/seg-' in body, body[:500]
                segment = re.search(r'/relay/'+NAME+r'/(seg-\d+\.ts)', body).group(1)
                path, _ = relay.segment_path(NAME, segment)
                assert path.read_bytes()[:1] == b'\x47'
                again = relay.ensure(NAME, url, '测试频道')
                assert again['process'] is item['process'], '并发请求未复用同一中继'
                process = item['process']
                directory = Path(item['directory'])
            finally:
                relay.close(NAME)
            assert process.poll() is not None and not directory.exists()
    finally:
        producer.terminate()
        try:
            producer.wait(3)
        except subprocess.TimeoutExpired:
            producer.kill()


def export_rewrite():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        with patch.object(service, 'DATA', root), patch.object(app, 'DATA', root):
            service.init()
            with service.db() as c:
                cfg = service.config(c)
                cfg.update(mode='merge', relay_publish=True)
                service.save_config(c, cfg)
                source_url = 'udp://239.94.0.122:5140'
                flv_url = 'http://example.invalid/live/stream.flv'
                raw_url = 'http://example.invalid/live/channel?id=7'
                http_url = 'http://example.invalid/live/playlist.m3u8'
                c.execute("insert into sources(name,kind,enabled,priority,items) values('relay-test','playlist',1,1,?)",
                          (service.encode([{'name': '测试频道', 'url': source_url, 'attrs': {}, 'options': []},
                                           {'name': 'FLV频道', 'url': flv_url, 'attrs': {}, 'options': []},
                                           {'name': '无后缀频道', 'url': raw_url, 'attrs': {}, 'options': []},
                                           {'name': 'HLS频道', 'url': http_url, 'attrs': {}, 'options': []}]),))
                c.execute("insert into route_modes values(?,?,?)", ('测试频道', source_url, 'on'))
                c.execute("insert into route_modes values(?,?,?)", ('FLV频道', flv_url, 'on'))
                c.execute("insert into route_modes values(?,?,?)", ('无后缀频道', raw_url, 'on'))
                c.execute("insert into route_modes values(?,?,?)", ('HLS频道', http_url, 'on'))
                raw_result = {'quality': '流畅', 'method': 'quick', 'status': '保留', 'speed': 220,
                              'resolution': {'width': 1280, 'height': 720}, 'seconds': 8,
                              'at': '2026-12-16T00:00:00Z', 'entry_format': 'flv',
                              'evidence': {'qualification': {'assessment': '保留', 'criteria': 'both',
                                                              'min_speed': 100, 'min_height': 720}}}
                c.execute("insert or replace into tests values(?,?)", (raw_url, service.encode(raw_result)))
                hls_result = {**raw_result, 'entry_format': None}
                hls_result.pop('entry_format')
                c.execute("insert or replace into tests values(?,?)", (http_url, service.encode(hls_result)))
            server = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/live.m3u', timeout=10) as response:
                    body = response.read().decode()
                ident = route_id(source_url)
                assert f'/relay/{ident}.m3u8' in body, body[:500]
                assert 'udp://' not in body, body[:500]
                assert f'/relay/{route_id(flv_url)}.m3u8' in body, body[:500]
                assert flv_url not in body, body[:500]
                raw_ident = route_id(raw_url)
                assert f'/relay/{raw_ident}.m3u8' in body, body[:500]
                assert raw_url not in body, body[:500]
                assert http_url in body and f'/relay/{route_id(http_url)}.m3u8' not in body, body[:500]
                assert app.published_relay(raw_ident) == (raw_url, '无后缀频道', []), app.published_relay(raw_ident)
                assert app.published_relay(route_id(http_url)) is None
            finally:
                server.shutdown()
                server.server_close()


def flv_relay_flow():
    if not FF:
        print('SKIP: 本机无 FFmpeg，跳过真实 HTTP-FLV 命名中继。')
        return
    seen = []

    class FlvHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('User-Agent', ''),
                         self.headers.get('Referer', '')))
            if self.path.split('?', 1)[0] != '/live/stream':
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

    flv_server = ThreadingHTTPServer(('127.0.0.1', 0), FlvHandler)
    flv_server.daemon_threads = True
    threading.Thread(target=flv_server.serve_forever, daemon=True).start()
    # No .flv suffix on purpose: only the probe result can identify this entry.
    flv_url = f'http://127.0.0.1:{flv_server.server_port}/live/stream?token=relay'
    options = ['#EXTVLCOPT:http-user-agent=RelayAgent/1.0',
               '#EXTVLCOPT:http-referer=https://relay.example/live']
    relay.close_all()
    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(service, 'DATA', root), patch.object(app, 'DATA', root), \
                 patch.dict(os.environ, {'FFMPEG_BIN': FF, 'IPTV_TRANSPORT_PROBE_SECONDS': '4'}):
                service.init()
                with service.db() as c:
                    cfg = service.config(c)
                    cfg.update(mode='merge', relay_publish=True)
                    service.save_config(c, cfg)
                    c.execute("insert into sources(name,kind,enabled,priority,items) values('flv-relay','playlist',1,1,?)",
                              (service.encode([{'name': 'FLV中继频道', 'url': flv_url, 'attrs': {}, 'options': options}]),))
                    c.execute("insert into route_modes values(?,?,?)", ('FLV中继频道', flv_url, 'on'))
                service.job.update(stop_line=False, stop_queue=False, active_lines={},
                                   probe_policy=service.DEFAULT, run_id='flv-relay-test')
                verdict = service.probe(flv_url, 'quick', options)
                assert verdict.get('entry_format') == 'flv', verdict
                assert verdict.get('resolution', {}).get('height') == 720, verdict
                with service.db() as c:
                    c.execute("insert or replace into tests values(?,?)", (flv_url, service.encode(verdict)))
                server = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    ident = route_id(flv_url)
                    with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/live.m3u', timeout=10) as response:
                        playlist = response.read().decode()
                    assert f'/relay/{ident}.m3u8' in playlist and flv_url not in playlist, playlist[:500]
                    with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/relay/{ident}.m3u8', timeout=25) as response:
                        body = response.read().decode()
                    assert '#EXTM3U' in body and f'/relay/{ident}/seg-' in body, body[:500]
                    segment = re.search(r'/relay/'+ident+r'/(seg-\d+\.ts)', body).group(1)
                    with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/relay/{ident}/{segment}', timeout=10) as response:
                        data = response.read(188)
                    assert data[:1] == b'\x47', data[:16]
                    assert any(ua == 'RelayAgent/1.0' and ref == 'https://relay.example/live'
                               for _, ua, ref in seen), seen
                finally:
                    relay.close_all()
                    server.shutdown()
                    server.server_close()
    finally:
        flv_server.shutdown()
        flv_server.server_close()


def main():
    classification()
    relay_flow()
    flv_relay_flow()
    export_rewrite()
    relay.close_all()
    print('PASS: 非 HTTP(S)、HTTP-FLV 与检测确认为裸流的无后缀入口在发布清单中改写为 /relay/*.m3u8；命名中继可启动、复用、读取分片、透传请求头并清理。')


if __name__ == '__main__':
    main()
