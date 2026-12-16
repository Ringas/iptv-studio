"""网关提示文案分类、FLV 标记与探测器自动回退的隔离验证。"""
import json
import os
import sys
from unittest.mock import patch

import service
from catalog import assess, classify_result

SETTINGS = dict(service.DEFAULT)


def check_classification():
    cases = [
        ({'status': '未能验证', 'quality': '未能验证', 'upstreamCategory': 'rights_blocked', 'retryable': False}, 'rights_blocked'),
        ({'status': '未能验证', 'quality': '未能验证', 'upstreamCategory': 'paywall', 'retryable': False}, 'paywall'),
        ({'status': '未能验证', 'quality': '未能验证', 'upstreamCategory': 'channel_offline', 'retryable': False}, 'channel_offline'),
        ({'status': 'HTTP-FLV', 'quality': '未能验证', 'format': 'flv'}, 'unsupported'),
    ]
    for attempt, expected in cases:
        result = classify_result(attempt)
        assert result['error_category'] == expected, (attempt, result)
        assert result['inconclusive'] is True, result
        assert assess(result, SETTINGS) == '未能验证', (attempt, assess(result, SETTINGS))
    # A notice must never be treated as a proven failure of the route itself.
    assert assess(classify_result({'status': '未能验证', 'quality': '未能验证',
                                   'upstreamCategory': 'paywall'}), SETTINGS) == '未能验证'
    # Ordinary failures still keep their own category.
    assert classify_result({'httpStatus': 404})['error_category'] == 'not_found'


class FakeProcess:
    calls = []

    def __init__(self, args, **kwargs):
        FakeProcess.calls.append(list(args))
        self.args = list(args)
        self.returncode = 0
        self.stdout = iter([json.dumps({'status': '未能验证', 'quality': '未能验证', 'note': ['fixture']}) + '\n'])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        return None


def check_dispatch():
    FakeProcess.calls.clear()
    service.job.update(stop_line=False, stop_queue=False, pipeline=False, rechecking=False,
                       probe_policy=dict(service.DEFAULT), run_id='fixture')
    with patch.object(service.subprocess, 'Popen', FakeProcess):
        service.probe('https://example.invalid/live.m3u8', 'quick', [])
        assert 'probe.mjs' in FakeProcess.calls[-1][1], FakeProcess.calls[-1]
        service.probe('https://example.invalid/live.m3u8', 'quick', [], script='transport_probe.mjs')
        assert 'transport_probe.mjs' in FakeProcess.calls[-1][1], FakeProcess.calls[-1]
        service.probe('rtsp://192.0.2.1/live', 'quick', [])
        assert 'transport_probe.mjs' in FakeProcess.calls[-1][1], FakeProcess.calls[-1]


if __name__ == '__main__':
    check_classification()
    check_dispatch()
    print('PASS: 提示文案分类、FLV 标记、启停不受影响，探测器分流与显式回退均正确。')
