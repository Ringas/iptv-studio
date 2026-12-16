import base64, json, os, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request
from contextlib import contextmanager
from pathlib import Path

project = Path(__file__).resolve().parent

def free_port():
    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]; sock.close()
    return port

def request(port, path, host=None, method='GET', data=None, auth=None):
    host = host or f'127.0.0.1:{port}'
    body = json.dumps(data).encode() if data is not None else None
    headers = {'Host': host, **({'Content-Type': 'application/json'} if body is not None else {}),
               **({'Authorization': auth} if auth else {})}
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, res.read(), res.headers
    except urllib.error.HTTPError as err:
        return err.code, err.read(), err.headers

def basic(user, password):
    return 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()

def assert_headers(headers):
    assert headers.get('X-Frame-Options') == 'DENY', headers
    assert headers.get('X-Content-Type-Options') == 'nosniff', headers
    assert headers.get('Referrer-Policy') == 'no-referrer', headers
    assert "frame-ancestors 'none'" in (headers.get('Content-Security-Policy') or ''), headers
    assert 'camera=()' in (headers.get('Permissions-Policy') or ''), headers
    assert headers.get('Server') == 'iptv-studio', headers.get('Server')

@contextmanager
def running(port, data_dir, log_path, extra=None):
    env = {**os.environ, 'DATA_DIR': data_dir, 'PORT': str(port), 'BIND': '127.0.0.1',
           'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUNBUFFERED': '1', 'IPTV_LOG_COLOR': '0',
           'IPTV_AUTH_MAX_FAILURES': '3', 'IPTV_AUTH_WINDOW_SECONDS': '2'}
    for key in ('PUBLIC_BASE_URL', 'ALLOW_PUBLIC_ACCESS', 'ADMIN_PASSWORD'):
        env.pop(key, None)
    if extra: env.update(extra)
    log = open(log_path, 'wb')
    proc = subprocess.Popen([sys.executable, 'app.py'], cwd=project, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(80):
            try:
                if request(port, '/health')[0] == 200: break
            except OSError: pass
            time.sleep(0.15)
        else: raise RuntimeError('app did not start')
        yield proc
    finally:
        proc.terminate()
        try: proc.wait(timeout=8)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)
        log.close()

with tempfile.TemporaryDirectory() as folder:
    port = free_port(); log_path = Path(folder) / 'server.log'
    domain = 'cctv.wozo.cc:59364'
    with running(port, folder, log_path):
        # LAN access still works, but the LAN origin is kept as the generated base.
        code, body, headers = request(port, '/health')
        assert code == 200 and body == b'ok'; assert_headers(headers)

        # Denied cross-network requests get a generic response; reasons stay in the log.
        for host in ('evil.example:59364', '192.0.2.10:8788'):
            code, body, headers = request(port, '/health', host=host)
            assert code == 403 and body.decode() == '访问被拒绝', (code, body)
            assert_headers(headers)
            for leak in ('局域网', '对外访问', '未配置', 'Host', '密码'):
                assert leak not in body.decode(), (host, body)

        # Configure the external address from the LAN page; the domain now passes admission.
        code, body, _ = request(port, '/api/settings', method='POST', data={'public_base_url': 'https://cctv.wozo.cc:59364'})
        assert code == 200, (code, body)
        assert request(port, '/health', host=domain)[0] == 200
        assert request(port, '/live.m3u', host=domain)[0] == 200
        code, body, _ = request(port, '/health', host='other.example:59364')
        assert code == 403 and body.decode() == '访问被拒绝'

        # Management console via the external host without a password: generic 403, never the setup hint.
        code, body, headers = request(port, '/', host=domain)
        assert code == 403 and body.decode() == '访问被拒绝', (code, body)
        assert_headers(headers)
        for leak in ('密码', '局域网', '公网', '设置'):
            assert leak not in body.decode(), body
        assert request(port, '/api/state', host=domain)[0] == 403

        # Weak page passwords are rejected; setting a strong one succeeds.
        code, body, _ = request(port, '/api/access-password', method='POST', data={'password': '1234567'})
        assert code == 400 and '至少 8 位' in body.decode(), (code, body)
        code, body, _ = request(port, '/api/access-password', method='POST', data={'password': 'test-pass-123'})
        assert code == 200, (code, body)

        # Now auth is required everywhere; missing credentials get a standard 401 challenge.
        code, body, headers = request(port, '/api/state')
        assert code == 401 and body == '需要登录'.encode() and headers.get('WWW-Authenticate','').startswith('Basic '), (code, body)
        assert_headers(headers)
        code, body, headers = request(port, '/', host=domain)
        assert code == 401 and body == '需要登录'.encode(), (code, body)

        # Brute-force throttle: 3 bad attempts, then even the right password is temporarily refused.
        for _ in range(3):
            code, body, _ = request(port, '/api/state', auth=basic('admin', 'wrong-pass'))
            assert code == 401 and body == '需要登录'.encode(), (code, body)
        code, body, headers = request(port, '/api/state', auth=basic('admin', 'test-pass-123'))
        assert code == 429, (code, body)
        assert body.decode() == '请求过多，请稍后重试'
        assert headers.get('Retry-After') and 1 <= int(headers['Retry-After']) <= 3, headers.get('Retry-After')
        assert_headers(headers)
        # Window expires, correct credentials work again, and success clears the counter.
        time.sleep(2.2)
        code, body, _ = request(port, '/api/state', auth=basic('admin', 'test-pass-123'))
        assert code == 200, (code, body)
        code, _, _ = request(port, '/api/state', auth=basic('admin', 'wrong-pass'))
        assert code == 401
        code, _, _ = request(port, '/api/state', auth=basic('admin', 'test-pass-123'))
        assert code == 200

    log = log_path.read_text(encoding='utf-8', errors='replace')
    for expected in ('未配置对外访问地址', '请求 Host 与对外访问地址不匹配', '管理台未设置访问密码，已拒绝跨网络访问',
                     '管理台认证信息无效', '管理台认证失败次数过多，已临时限制'):
        assert expected in log, (expected, log[-4000:])
    for secret in ('test-pass-123', 'wrong-pass', base64.b64encode(b'admin:wrong-pass').decode()):
        assert secret not in log, secret

# Data-plane limits are tunable via environment variables (defaults: 128 connections / 30s timeout).
base_env = {k: v for k, v in os.environ.items() if k not in ('IPTV_MAX_CONNECTIONS', 'IPTV_REQUEST_TIMEOUT')}
probe = subprocess.run([sys.executable, '-c', 'import app; print(app.MAX_CONNECTIONS, app.REQUEST_TIMEOUT, app.Handler.timeout, app.LimitedHTTPServer.request_queue_size)'],
                       cwd=project, env=base_env, capture_output=True, text=True, check=True)
assert probe.stdout.strip() == '128 30 30 128', probe.stdout
probe = subprocess.run([sys.executable, '-c', 'import app; print(app.MAX_CONNECTIONS, app.REQUEST_TIMEOUT, app.Handler.timeout, app.LimitedHTTPServer.request_queue_size)'],
                       cwd=project, env={**base_env, 'IPTV_MAX_CONNECTIONS': '256', 'IPTV_REQUEST_TIMEOUT': '45'}, capture_output=True, text=True, check=True)
assert probe.stdout.strip() == '256 45 45 256', probe.stdout
probe = subprocess.run([sys.executable, '-c', 'import app; print(app.MAX_CONNECTIONS, app.REQUEST_TIMEOUT)'],
                       cwd=project, env={**base_env, 'IPTV_MAX_CONNECTIONS': 'bogus', 'IPTV_REQUEST_TIMEOUT': 'bogus'}, capture_output=True, text=True, check=True)
assert probe.stdout.strip() == '128 30', probe.stdout

# A stalled client is dropped after IPTV_REQUEST_TIMEOUT seconds, and overflow gets 503.
with tempfile.TemporaryDirectory() as folder:
    port = free_port(); log_path = Path(folder) / 'limits.log'
    with running(port, folder, log_path, {'IPTV_MAX_CONNECTIONS': '1', 'IPTV_REQUEST_TIMEOUT': '1'}):
        held = socket.create_connection(('127.0.0.1', port), timeout=5)
        held.sendall(b'GET /health HTTP/1.0\r\n')
        time.sleep(0.25)
        code, body, _ = request(port, '/health')
        assert code == 503, (code, body)
        # The stalled connection times out and releases its slot.
        held.settimeout(4)
        started = time.monotonic()
        try:
            while held.recv(4096): pass
        except (socket.timeout, ConnectionResetError): pass
        assert time.monotonic() - started < 4, 'stalled client was not timed out'
        held.close()
        time.sleep(0.2)
        assert request(port, '/health')[0] == 200

# A weak deployment password still starts but leaves a warning in the log.
with tempfile.TemporaryDirectory() as folder:
    port = free_port(); log_path = Path(folder) / 'weak.log'
    with running(port, folder, log_path, {'ADMIN_PASSWORD': 'short'}):
        assert request(port, '/health')[0] == 200
    log = log_path.read_text(encoding='utf-8', errors='replace')
    assert '部署配置的管理密码少于 8 位' in log and 'short' not in log

print('PASS: 访问拒绝原因仅记录后台日志；对外访问域名准入与管理密码仍正常；登录失败按来源限速、密码至少 8 位；安全响应头与低指纹 Server 头生效；并发上限与超时可由环境变量调整（默认 128/30 秒）并正确生效。')
