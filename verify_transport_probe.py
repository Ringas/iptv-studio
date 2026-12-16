"""非 HTTP(S) 协议探测器的隔离回归：真实 UDP 采样 + 服务层分流。"""
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import catalog
import service

FF = os.getenv('FFMPEG_BIN') or shutil.which('ffmpeg')


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def real_udp_probe():
    port = free_port()
    address = f'udp://127.0.0.1:{port}'
    producer = subprocess.Popen([
        FF, '-v', 'error', '-re', '-f', 'lavfi',
        '-i', 'testsrc2=size=1280x720:rate=25',
        '-c:v', 'mpeg2video', '-b:v', '3M', '-f', 'mpegts',
        f'udp://127.0.0.1:{port}'
    ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        time.sleep(1)
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(service, 'DATA', Path(folder)), \
             patch.dict(os.environ, {
                 'IPTV_TRANSPORT_PROBE_SECONDS': '4',
                 'IPTV_PROBE_POLICY': json.dumps({'criteria': 'both', 'min_speed': 100, 'min_height': 720}),
             }):
            service.init()
            service.job.update(stop_line=False, stop_queue=False, active_lines={},
                               probe_policy=service.DEFAULT, run_id='transport-test')
            result = service.probe(address, 'quick', [])
    finally:
        producer.terminate()
        try:
            producer.wait(3)
        except subprocess.TimeoutExpired:
            producer.kill()
    assert result.get('transport') == 'udp', result
    assert result.get('quality') == '流畅', result
    assert result.get('status') == '保留', result
    assert result.get('speed', 0) > 100, result
    assert result.get('resolution', {}).get('height') == 720, result
    assert result.get('evidence', {}).get('decode', {}).get('frames', 0) >= 1, result
    assert result.get('startup') is not None and result['startup'] < 4, result
    assert catalog.assess(result, {'criteria': 'both', 'min_speed': 100, 'min_height': 720}) == '保留'
    return result


def real_flv_probe():
    """入口返回 HTTP-FLV 字节流：probe.mjs 识别后回退 transport_probe.mjs 真实采样。"""
    with tempfile.TemporaryDirectory() as folder:
        clip = Path(folder) / 'fixture.flv'
        made = subprocess.run([
            FF, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
            '-f', 'lavfi', '-i', 'sine=frequency=440:duration=10',
            '-t', '10', '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
            '-b:v', '1500k', '-maxrate', '1500k', '-bufsize', '3000k', '-pix_fmt', 'yuv420p',
            '-g', '25', '-c:a', 'aac', '-b:a', '64k', '-f', 'flv', str(clip)
        ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert made.returncode == 0, made.stderr.decode('utf-8', 'replace')[-400:]
        payload = clip.read_bytes()
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.headers.get('User-Agent', ''), self.headers.get('Referer', ''),
                             self.headers.get('Origin', '')))
                if self.path.split('?', 1)[0] != '/live/stream.flv':
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'video/x-flv')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            def log_message(self, *args):
                pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_address[1]}/live/stream.flv'
            options = ['#EXTVLCOPT:http-user-agent=StudioProbe/1.0',
                       '#EXTVLCOPT:http-referer=https://ref.example/live',
                       '#EXTVLCOPT:http-origin=https://ref.example']
            with tempfile.TemporaryDirectory() as data, \
                 patch.object(service, 'DATA', Path(data)), \
                 patch.dict(os.environ, {
                     'IPTV_TRANSPORT_PROBE_SECONDS': '6',
                     'IPTV_PROBE_POLICY': json.dumps({'criteria': 'both', 'min_speed': 100, 'min_height': 720}),
                 }):
                service.init()
                service.job.update(stop_line=False, stop_queue=False, active_lines={},
                                   probe_policy=service.DEFAULT, run_id='flv-test')
                raw = service._probe_once(url, 'quick', options)
                assert raw.get('status') == 'HTTP-FLV' and raw.get('format') == 'flv', raw
                assert raw.get('quality') == '未能验证' and not raw.get('retryable'), raw
                result = service.probe(url, 'quick', options)
                assert result.get('entry_format') == 'flv', result
        finally:
            server.shutdown()
            server.server_close()
    assert result.get('transport') == 'http', result
    assert result.get('quality') == '流畅', result
    assert result.get('status') == '保留', result
    assert result.get('speed', 0) > 100, result
    assert result.get('resolution', {}).get('height') == 720, result
    assert result.get('evidence', {}).get('decode', {}).get('frames', 0) >= 1, result
    assert catalog.assess(result, {'criteria': 'both', 'min_speed': 100, 'min_height': 720}) == '保留'
    classified = catalog.classify_result(result)
    assert not classified.get('inconclusive'), classified
    assert any(ua == 'StudioProbe/1.0' and ref == 'https://ref.example/live'
               and origin == 'https://ref.example' for ua, ref, origin in seen), seen
    return result


class FakeProcess:
    calls = []

    def __init__(self, args, **kwargs):
        self.args = args
        self.returncode = 0
        self.stdout = io.StringIO(
            '{"sample":true,"phase":"采样中","seconds":1,"speed":220}\n'
            + json.dumps({'method': 'quick', 'status': '保留', 'quality': '流畅',
                          'speed': 220, 'seconds': 8, 'resolution': {'height': 720},
                          'note': [], 'evidence': {}}) + '\n'
        )
        FakeProcess.calls.append(args)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def wait(self):
        return 0

    def poll(self):
        return 0

    def kill(self):
        return None


def dispatch_checks():
    FakeProcess.calls.clear()
    url = 'rtsp://127.0.0.1:554/live'
    state = {'stop_line': False, 'stop_queue': False, 'active_lines': {}, 'probe_policy': service.DEFAULT}
    with patch.object(service.subprocess, 'Popen', FakeProcess), patch.dict(service.job, state):
        result = service.probe(url, 'quick', [])
    args = FakeProcess.calls[-1]
    assert args[1].endswith('transport_probe.mjs'), args
    assert args[2] == url and '--quick' in args, args
    assert result['speed'] == 220, result
    assert result['evidence'] == {}, result

    hls = 'https://example.invalid/live.m3u8'
    with patch.object(service.subprocess, 'Popen', FakeProcess), patch.dict(service.job, state):
        service.probe(hls, 'quick', [])
    assert FakeProcess.calls[-1][1].endswith('probe.mjs'), FakeProcess.calls[-1]

    def fake_probe(entry):
        class Process(FakeProcess):
            def __init__(self, args, **kwargs):
                self.args = args
                self.returncode = 0
                payload = {'method': 'quick', 'status': '保留', 'quality': '流畅',
                           'speed': 220, 'seconds': 8, 'resolution': {'height': 720},
                           'note': [], 'evidence': {}} if args[1].endswith('transport_probe.mjs') else entry
                self.stdout = io.StringIO(json.dumps(payload) + '\n')
                FakeProcess.calls.append(args)
        return Process

    for entry in ({'method': 'quick', 'status': 'HTTP-TS', 'format': 'ts', 'quality': '未能验证'},
                  {'method': 'quick', 'status': '暂时失败', 'format': 'flv', 'quality': '暂时失败'}):
        before = len(FakeProcess.calls)
        with patch.object(service.subprocess, 'Popen', fake_probe(entry)), patch.dict(service.job, state):
            result = service.probe(hls, 'quick', [])
        scripts = [call[1] for call in FakeProcess.calls[before:]]
        assert len(scripts) == 2 and scripts[0].endswith('probe.mjs') and scripts[1].endswith('transport_probe.mjs'), scripts
        assert result['status'] == '保留', result
        assert result.get('entry_format') == ('ts' if entry['status'] == 'HTTP-TS' else 'flv'), result
    before = len(FakeProcess.calls)
    with patch.object(service.subprocess, 'Popen', fake_probe({'method': 'quick', 'status': '保留',
                                                              'quality': '流畅', 'speed': 220,
                                                              'resolution': {'height': 720},
                                                              'note': [], 'evidence': {}})), patch.dict(service.job, state):
        result = service.probe(hls, 'quick', [])
    assert len(FakeProcess.calls) == before + 1 and FakeProcess.calls[-1][1].endswith('probe.mjs')
    assert result['status'] == '保留', result


def main():
    udp = flv = None
    if FF:
        udp = real_udp_probe()
        flv = real_flv_probe()
    else:
        print('SKIP: 本机无 FFmpeg，跳过真实 UDP/FLV 采样；协议分流与判定规则仍执行。')
    dispatch_checks()
    detail = f" UDP {udp['speed']} KB/s · {udp['resolution']['height']}p" if udp else ''
    flv_detail = f" · FLV {flv['speed']} KB/s · {flv['resolution']['height']}p" if flv else ''
    print('PASS: 服务层按 scheme 分流，非 HTTP(S) 与 HTTP-TS/HTTP-FLV 走 transport_probe.mjs，HLS 原路径保持 probe.mjs。' + detail + flv_detail)


if __name__ == '__main__':
    main()
