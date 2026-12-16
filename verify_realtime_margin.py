"""The HLS gate must measure playback margin, not burst download speed.

A live fixture serves the same 2-second segments at two byte rates:
slow (~200 KB/s) keeps the old "speed > 100 KB/s" rule happy but cannot hold
realtime, fast (~2 MB/s) can. Both must be distinguishable by realtime_margin.
"""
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

import catalog

ROOT = Path(__file__).resolve().parent
FFMPEG = os.getenv('FFMPEG_BIN') or shutil.which('ffmpeg')
POLICY = {'criteria': 'both', 'min_speed': 100, 'min_height': 720, 'realtime_margin': 1.2}
RATES = {'slow': 200 * 1024, 'fast': 2048 * 1024}


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def build(segments):
    target = segments / 's%03d.ts'
    subprocess.run([FFMPEG, '-hide_banner', '-v', 'error', '-f', 'lavfi',
                    '-i', 'testsrc2=size=1280x720:rate=25', '-f', 'lavfi',
                    '-i', 'sine=frequency=1000:sample_rate=48000', '-t', '14',
                    '-c:v', 'libx264', '-preset', 'veryfast', '-b:v', '2000k', '-c:a', 'aac',
                    '-g', '50', '-keyint_min', '50', '-sc_threshold', '0',
                    '-f', 'hls', '-hls_time', '2', '-hls_list_size', '0',
                    '-hls_segment_filename', str(target), str(segments / 'index.m3u8')],
                   check=True, capture_output=True)


class Fixture:
    """Endless live window; each rate gets its own path prefix."""

    def __init__(self, segments):
        self.segments = sorted(p.name for p in segments.glob('*.ts'))
        self.started = time.monotonic()
        self.root = segments
        rate = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'

            def log_message(self, *args):
                pass

            def do_GET(self):
                match = re.match(r'^/rate/(\w+)/(.+)$', self.path)
                if not match or match.group(1) not in RATES:
                    self.send_error(404)
                    return
                name, target = match.group(1), match.group(2)
                if target == 'live.m3u8':
                    body = rate.playlist()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                path = rate.root / os.path.basename(target)
                if not path.exists():
                    self.send_error(404)
                    return
                size = path.stat().st_size
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp2t')
                self.send_header('Content-Length', str(size))
                self.end_headers()
                began = time.monotonic()
                sent = 0
                with path.open('rb') as stream:
                    while sent < size:
                        chunk = stream.read(16384)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
                        delay = began + sent / RATES[name] - time.monotonic()
                        if delay > 0:
                            time.sleep(delay)

        self.server = ThreadingHTTPServer(('127.0.0.1', free_port()), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def playlist(self):
        head = 2 + int((time.monotonic() - self.started) // 2)
        first = max(0, head - 3)
        lines = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-TARGETDURATION:2',
                 f'#EXT-X-MEDIA-SEQUENCE:{first}']
        for index in range(first, head + 1):
            lines.append('#EXTINF:2.000000,')
            lines.append(self.segments[index % len(self.segments)])
        return ('\n'.join(lines) + '\n').encode()

    def url(self, name):
        return f'http://127.0.0.1:{self.server.server_port}/rate/{name}/live.m3u8'

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def probe(url):
    result = subprocess.run(['node', str(ROOT / 'probe.mjs'), url, '--quick'],
                            capture_output=True, text=True, timeout=120,
                            env={**os.environ, 'FFMPEG_BIN': FFMPEG})
    lines = [line for line in result.stdout.strip().splitlines() if line.startswith('{')]
    assert lines, result.stdout + result.stderr
    return json.loads(lines[-1])


def gate_checks():
    # Missing margin data (records written before the gate existed) keeps the old rule.
    assert catalog.assess({'speed': 50, 'quality': '初检可播', 'seconds': 8}, POLICY) == '速率未达标'
    assert catalog.assess({'speed': 50, 'quality': '初检可播', 'seconds': 8, 'resolution': {'height': 720},
                           'realtime_margin': 2.0}, POLICY) == '保留'
    # Equal to the threshold passes, like the height rule.
    assert catalog.assess({'speed': 5000, 'quality': '初检可播', 'seconds': 8, 'resolution': {'height': 720},
                           'realtime_margin': 1.2}, POLICY) == '保留'
    assert catalog.assess({'speed': 5000, 'quality': '初检可播', 'seconds': 8, 'resolution': {'height': 720},
                           'realtime_margin': 1.19}, POLICY) == '实时余量不足'
    # Resolution-only criteria ignore bandwidth entirely.
    assert catalog.assess({'speed': 1, 'realtime_margin': 0.2, 'quality': '初检可播',
                           'seconds': 8, 'resolution': {'height': 720}},
                          {**POLICY, 'criteria': 'resolution'}) == '保留'
    assert catalog.qualification_policy(POLICY)['realtime_margin'] == 1.2
    # A record from before the gate must not be invalidated by the new key alone.
    assert catalog.policy_changed({'evidence': {'qualification': {
        'criteria': 'both', 'min_speed': 100, 'min_height': 720}}}, POLICY) is False


def main():
    if not FFMPEG:
        raise SystemExit('需要 FFmpeg')
    gate_checks()
    with tempfile.TemporaryDirectory(prefix='margin-fixture-') as work:
        segments = Path(work) / 'seg'
        segments.mkdir()
        build(segments)
        fixture = Fixture(segments)
        try:
            slow = probe(fixture.url('slow'))
            fast = probe(fixture.url('fast'))
        finally:
            fixture.close()
    # The old rule only saw download speed, so both rates "passed".
    assert slow['speed'] > POLICY['min_speed'], slow
    assert fast['speed'] > POLICY['min_speed'], fast
    assert slow['realtime_margin'] < 1.2, slow
    assert fast['realtime_margin'] >= 1.2, fast
    # Displayed bitrate must be media bytes per media second, not prefetch speed.
    for row in (slow, fast):
        bitrate = row.get('media_bitrate')
        assert bitrate and 50 <= bitrate <= 4000, row
    # Throttled below the stream's own bitrate: that is exactly why margin < 1.
    assert slow['media_bitrate'] > slow['speed'], slow
    assert fast['media_bitrate'] < fast['speed'] / 2, fast
    assert catalog.bitrate_display(fast) == catalog.speed_display(fast['media_bitrate'])
    assert catalog.assess(slow, POLICY) == '实时余量不足', slow
    assert catalog.assess(fast, POLICY) == '保留', fast
    print(f"PASS: 限速 200KB/s 时速率 {slow['speed']} KB/s 旧规则通过、余量 {slow['realtime_margin']} 倍判定不足；"
          f"正常速率 {fast['speed']} KB/s 余量 {fast['realtime_margin']} 倍通过。")


if __name__ == '__main__':
    main()
