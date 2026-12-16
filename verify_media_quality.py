"""Playable-but-broken streams must fail: audio, freeze, black, silence, mosaic,
A/V desync and stalls. Dark scenes must NOT be reported as black.

Fixtures are generated locally with FFmpeg and served as an endless live HLS
window. No external network or subscription is used.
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
POLICY = {'criteria': 'both', 'min_speed': 100, 'min_height': 720,
          'realtime_margin': 1.2, 'max_stall_ratio': 0.05}


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def build_samples(folder):
    """MPEG-TS fixtures: normal, no audio, frozen, black, dark, silent,
    A/V desync (audio shifted 2s) and macroblock corruption (flipped bytes)."""
    video = ['-c:v', 'libx264', '-preset', 'ultrafast']
    sine = ['-f', 'lavfi', '-i', 'sine=frequency=1000:sample_rate=48000']
    jobs = {
        'av': ['-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
               *sine, *video, '-b:v', '1500k', '-c:a', 'aac'],
        'no_audio': ['-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
                     *video, '-b:v', '1500k'],
        'frozen': ['-f', 'lavfi', '-i', 'color=c=red:s=1280x720:r=25:d=6',
                   *sine, *video, '-c:a', 'aac'],
        'black': ['-f', 'lavfi', '-i', 'color=c=black:s=1280x720:r=25:d=6',
                  *sine, *video, '-c:a', 'aac'],
        # Dark but moving scene (testsrc2 scaled down then darkened): verifies
        # the black gate does not fire on dim content, without also being frozen.
        'dark': ['-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
                 '-f', 'lavfi', '-i', 'sine=frequency=1000:sample_rate=48000',
                 '-filter_complex', '[0:v]eq=brightness=-0.42:saturation=0[dv]',
                 '-map', '[dv]', '-map', '1:a', *video, '-b:v', '1500k', '-c:a', 'aac'],
        'silent': ['-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
                   '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                   *video, '-b:v', '1500k', '-c:a', 'aac'],
        'av_desync': ['-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25',
                      '-itsoffset', '2', *sine, *video, '-b:v', '1500k', '-c:a', 'aac'],
        # Slideshow-like stream: every frame moves, but only 2 frames/second.
        'low_fps': ['-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=2',
                    *sine, *video, '-b:v', '1500k', '-c:a', 'aac'],
    }
    for name, args in jobs.items():
        subprocess.run([FFMPEG, '-hide_banner', '-v', 'error', *args, '-t', '6',
                        '-f', 'mpegts', '-y', str(folder / f'{name}.ts')],
                       check=True, capture_output=True)
    # Corrupted macroblocks: flip payload bytes of the clean sample.
    data = bytearray((folder / 'av.ts').read_bytes())
    for offset in range(1000, len(data) - 200, 5000):
        for k in range(40):
            data[offset + k] ^= 0xFF
    (folder / 'corrupt.ts').write_bytes(data)
    # fMP4 (EXT-X-MAP) fixtures: 10 two-second fragments, plus one corrupted.
    target = folder / 'fmp4_av'
    target.mkdir(exist_ok=True)
    subprocess.run([FFMPEG, '-hide_banner', '-v', 'error',
                    '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=25:duration=20',
                    '-f', 'lavfi', '-i', 'sine=frequency=1000:sample_rate=48000:duration=20',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '1500k',
                    '-g', '50', '-keyint_min', '50', '-sc_threshold', '0', '-c:a', 'aac',
                    '-f', 'hls', '-hls_time', '2', '-hls_list_size', '0',
                    '-hls_segment_type', 'fmp4',
                    '-hls_fmp4_init_filename', 'init.mp4',
                    '-hls_segment_filename', str(target / 'seg%03d.m4s'),
                    '-y', str(target / 'out.m3u8')],
                   check=True, capture_output=True)
    corrupted = bytearray((target / 'seg000.m4s').read_bytes())
    for offset in range(6000, len(corrupted) - 200, 12000):
        for k in range(64):
            corrupted[offset + k] ^= 0xFF
    (target / 'corrupt.m4s').write_bytes(corrupted)


class LiveHLS:
    """Endless sliding window; optional per-segment delay simulates buffering."""

    def __init__(self, folder, delay=0, corrupt_after=None, fmp4=False):
        self.folder = folder
        self.delay = delay
        self.fmp4 = fmp4
        # Serve corrupt media from segment index corrupt_after onward, so the
        # defect only appears mid-window (after the opening decode).
        self.corrupt_after = corrupt_after
        self.started = time.monotonic()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'

            def log_message(self, *args):
                pass

            def do_GET(self):
                match = re.match(r'^/m/(\w+)/(live\.m3u8|init\.mp4|s\d+\.(?:ts|m4s))$', self.path)
                if not match:
                    self.send_error(404)
                    return
                name, target = match.groups()
                if self_server.fmp4:
                    base = folder / name
                    if not (base / 'init.mp4').exists():
                        self.send_error(404)
                        return
                else:
                    base = folder / f'{name}.ts'
                    if not base.exists():
                        self.send_error(404)
                        return
                if target == 'live.m3u8':
                    head = 2 + int((time.monotonic() - self_server.started) // 2)
                    if self_server.fmp4:
                        body = '#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n' \
                               f'#EXT-X-MEDIA-SEQUENCE:{max(0, head-3)}\n' \
                               '#EXT-X-MAP:URI="init.mp4"\n'
                        for index in range(max(0, head - 3), head + 1):
                            body += f'#EXTINF:2.0,\ns{index:03d}.m4s\n'
                    else:
                        body = '#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n' \
                               f'#EXT-X-MEDIA-SEQUENCE:{max(0, head-3)}\n'
                        for index in range(max(0, head - 3), head + 1):
                            body += f'#EXTINF:2.0,\ns{index:03d}.ts\n'
                    payload, ctype = body.encode(), 'application/vnd.apple.mpegurl'
                elif self_server.fmp4 and target == 'init.mp4':
                    payload, ctype = (folder / name / 'init.mp4').read_bytes(), 'video/mp4'
                elif self_server.fmp4:
                    if self_server.delay:
                        time.sleep(self_server.delay)
                    index = int(re.search(r's(\d+)\.m4s$', target).group(1))
                    segments = sorted((folder / name).glob('seg*.m4s'))
                    if (self_server.corrupt_after is not None
                            and index >= self_server.corrupt_after):
                        path = folder / name / 'corrupt.m4s'
                    else:
                        path = segments[index % len(segments)]
                    payload, ctype = path.read_bytes(), 'video/mp4'
                else:
                    if self_server.delay:
                        time.sleep(self_server.delay)
                    index = int(re.search(r's(\d+)\.ts$', target).group(1))
                    if (self_server.corrupt_after is not None
                            and name == 'av' and index >= self_server.corrupt_after):
                        base = folder / 'corrupt.ts'
                    payload, ctype = base.read_bytes(), 'video/mp2t'
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self_server = self
        self.http = ThreadingHTTPServer(('127.0.0.1', free_port()), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def url(self, name):
        return f'http://127.0.0.1:{self.http.server_port}/m/{name}/live.m3u8'

    def close(self):
        self.http.shutdown()
        self.http.server_close()


def probe(url, mode):
    result = subprocess.run(['node', str(ROOT / 'probe.mjs'), url, '--'+mode],
                            capture_output=True, text=True, timeout=180,
                            env={**os.environ, 'FFMPEG_BIN': FFMPEG})
    lines = [line for line in result.stdout.strip().splitlines() if line.startswith('{')]
    assert lines, result.stdout + result.stderr
    return json.loads(lines[-1])


def gate_checks():
    normal = {'speed': 5000, 'media_bitrate': 500, 'realtime_margin': 3,
              'method': 'continuous', 'quality': '初检可播', 'seconds': 8,
              'resolution': {'height': 720}}
    assert catalog.assess(normal, POLICY) == '保留'
    for issue in ('no_audio', 'frozen', 'black', 'silent', 'corruption',
                  'av_desync', 'low_fps'):
        assert catalog.assess({**normal, 'media_issues': [issue]}, POLICY) == '媒体异常'
    # A long window with real buffering fails even though bitrate/height pass.
    assert catalog.assess({**normal, 'stall_seconds': 8, 'seconds': 25}, POLICY) == '卡顿过多'
    # A brief stall inside a quick sample is tolerated; a clear one is not.
    assert catalog.assess({**normal, 'stall_seconds': 0.4, 'seconds': 8}, POLICY) == '保留'
    assert catalog.assess({**normal, 'stall_seconds': 2.5, 'seconds': 8}, POLICY) == '卡顿过多'
    # No stall tolerance: any estimated buffering in a long window fails.
    assert catalog.assess({**normal, 'stall_seconds': 0.5, 'seconds': 25}, POLICY) == '卡顿过多'
    # Old records without the new fields keep their previous verdict.
    old = {'speed': 5000, 'quality': '初检可播', 'seconds': 8, 'resolution': {'height': 720}}
    assert catalog.assess(old, POLICY) == '保留'
    # Stall tolerance is fixed at zero regardless of stale saved settings.
    assert catalog.qualification_policy(POLICY)['max_stall_ratio'] == 0.0
    assert catalog.qualification_policy({**POLICY, 'max_stall_ratio': 0.9})['max_stall_ratio'] == 0.0
    assert catalog.qualification_policy({**POLICY, 'realtime_margin': 5})['realtime_margin'] == 1.2


def main():
    if not FFMPEG:
        raise SystemExit('需要 FFmpeg')
    gate_checks()
    with tempfile.TemporaryDirectory(prefix='media-quality-') as work:
        folder = Path(work)
        build_samples(folder)
        server = LiveHLS(folder)
        try:
            names = ('av', 'no_audio', 'frozen', 'black', 'dark', 'silent',
                     'corrupt', 'av_desync', 'low_fps')
            results = {name: probe(server.url(name), 'quick') for name in names}
            delayed = LiveHLS(folder, delay=4)
            try:
                slow = probe(delayed.url('av'), 'continuous')
            finally:
                delayed.close()
            # Defect only appears mid-window (segment >=4): the opening decode
            # cannot see it; the full-window 512KB review must catch it.
            late = LiveHLS(folder, corrupt_after=4)
            try:
                mid = probe(late.url('av'), 'continuous')
            finally:
                late.close()
            # fMP4 (EXT-X-MAP): clean quick probe plus mid-window corruption.
            fmp4_server = LiveHLS(folder, fmp4=True)
            late_fmp4 = LiveHLS(folder, fmp4=True, corrupt_after=5)
            try:
                fmp4_clean = probe(fmp4_server.url('fmp4_av'), 'quick')
                fmp4_mid = probe(late_fmp4.url('fmp4_av'), 'continuous')
            finally:
                fmp4_server.close()
                late_fmp4.close()
        finally:
            server.close()
    assert results['av']['media_issues'] == [] and catalog.assess(results['av'], POLICY) == '保留', results['av']
    expected = {'no_audio': 'no_audio', 'frozen': 'frozen', 'black': 'black',
                'silent': 'silent', 'corrupt': 'corruption', 'av_desync': 'av_desync',
                'low_fps': 'low_fps'}
    for name, issue in expected.items():
        row = results[name]
        assert issue in (row.get('media_issues') or []), (name, row.get('media_issues'))
        assert catalog.assess(row, POLICY) == '媒体异常', (name, row)
    # Dark scene (Y~31) must not be reported as black: no false positives.
    assert 'black' not in (results['dark'].get('media_issues') or []), results['dark']
    assert catalog.assess(results['dark'], POLICY) == '保留', results['dark']
    assert results['av_desync'].get('media_quality', {}).get('av_sync_seconds', 0) >= 1.5
    # Mid-window corruption: opening segments are clean, review catches later.
    assert 'corruption' in (mid.get('media_issues') or []), mid.get('media_issues')
    assert catalog.assess(mid, POLICY) == '媒体异常', mid.get('quality')
    assert mid.get('media_quality', {}).get('window_review', {}).get('segments', 0) >= 4, mid.get('media_quality')
    # fMP4 (EXT-X-MAP) review: clean stream stays kept, mid-window corruption
    # is detected with the init segment included in the concatenated review.
    assert fmp4_clean.get('media_issues') == [] and catalog.assess(fmp4_clean, POLICY) == '保留', fmp4_clean
    fmp4_review = fmp4_clean.get('media_quality', {}).get('window_review', {})
    assert fmp4_review.get('init_included') is True and fmp4_review.get('segments', 0) >= 1, fmp4_review
    assert 'corruption' in (fmp4_mid.get('media_issues') or []), fmp4_mid.get('media_issues')
    assert fmp4_mid.get('media_quality', {}).get('window_review', {}).get('segments', 0) >= 4, fmp4_mid.get('media_quality')
    assert catalog.assess(fmp4_mid, POLICY) == '媒体异常', fmp4_mid.get('quality')
    # Late segments: media itself is fine, but real playback would keep buffering.
    assert (slow.get('stalls') or 0) > 0 and (slow.get('stall_seconds') or 0) >= 2, slow
    assert catalog.assess(slow, POLICY) in ('卡顿过多', '实时余量不足'), slow
    print('PASS: 正常/暗场保留；无音频/定格/黑屏/静音/花屏/音画不同步/低帧率判媒体异常并停用；'
          f"中途花屏经全程复核检出；延迟分片检出 {slow['stalls']} 次卡顿、{slow['stall_seconds']} 秒并停用。")


if __name__ == '__main__':
    main()
