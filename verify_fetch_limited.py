"""订阅读取需完整收流，不能把 HTTPResponse.read(n) 的短读当作 EOF。"""
import gzip
import io
from unittest.mock import patch

import service


class PartialResponse:
    def __init__(self, data, url):
        self.data = data
        self.url = url
        self.pos = 0

    def read(self, size=-1):
        if size is None or size < 0:
            size = len(self.data) - self.pos
        chunk = self.data[self.pos:self.pos + min(997, size)]
        self.pos += len(chunk)
        return chunk

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Opener:
    def __init__(self, data, url):
        self.data = data
        self.url = url

    def open(self, request, timeout=None):
        return PartialResponse(self.data, self.url)


def test_plain():
    body = (b'#EXTM3U\n' + b'#EXTINF:-1,\xe6\xb5\x8b\xe8\xaf\x95\nudp://239.1.1.1:5004\n') * 40
    with patch.object(service, 'build_opener', return_value=Opener(body, 'https://example.test/list.m3u')):
        got, base = service.fetch('https://example.test/list.m3u', 1024 * 1024)
    assert got == body and base.endswith('list.m3u'), (len(got), len(body))


def test_gzip():
    xml = ('<?xml version="1.0" encoding="UTF-8"?><tv>' +
           ''.join(f'<programme start="20261214000000 +0800" stop="20261214000100 +0800" channel="c{i}"><title>t{i}</title></programme>' for i in range(300)) +
           '</tv>').encode()
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode='wb') as stream:
        stream.write(xml)
    packed = buffer.getvalue()
    with patch.object(service, 'build_opener', return_value=Opener(packed, 'https://example.test/guide.xml.gz')):
        got, base = service.fetch('https://example.test/guide.xml.gz', 1024 * 1024)
    assert got == xml and base.endswith('guide.xml.gz'), (len(got), len(xml))


def test_limit():
    with patch.object(service, 'build_opener', return_value=Opener(b'x' * 5000, 'https://example.test/list.m3u')):
        try:
            service.fetch('https://example.test/list.m3u', 1000)
        except ValueError:
            return
    raise AssertionError('超过大小限制未报错')


def main():
    test_plain()
    test_gzip()
    test_limit()
    print('PASS: 短读响应可完整读取；GZIP 节目单正确解压；大小限制仍生效。')


if __name__ == '__main__':
    main()
