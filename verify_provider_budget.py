"""按 provider 分组的探测预算：组内不超过上游阈值，组间互不占用。"""
from unittest.mock import patch

import service


class Clock:
    def __init__(self):
        self.now = 1000.0

    def read(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)


def take(clock, url, taken):
    while True:
        delay = service.gateway_delay(url)
        if delay <= 0:
            break
        clock.sleep(delay)
    assert service.gateway_delay(url, reserve=True) == 0
    taken.append(clock.now)


def main():
    migu = [f'http://192.168.9.115:1905/60{i}0807420' for i in range(8)]
    ysp = [f'http://192.168.9.115:1905/relay/ysp-cctv{i}.m3u8' for i in range(8)]
    proxy = [f'http://192.168.9.115:1905/proxy/chongqing-{i}.m3u8' for i in range(4)]

    # 1. Provider identity drives the budget, not the shared host.
    assert service.provider_key(migu[0]) == '192.168.9.115:1905|migu'
    assert service.provider_key(ysp[0]) == '192.168.9.115:1905|ysp'
    assert service.provider_key(proxy[0]) == '192.168.9.115:1905|proxy'
    assert service.provider_key('https://cdn.example/a.m3u8') == 'cdn.example'

    # 2. One provider never consumes another provider's budget.
    clock = Clock()
    service.gateway_windows.clear()
    service.gateway_limits.clear()
    with patch.object(service, 'gateway_clock', clock.read):
        migu_times = []
        for url in migu[:service.PROBE_GROUP_MAX]:
            take(clock, url, migu_times)
        assert service.gateway_delay(migu[-1]) > 0, '组内超过预算后必须等待'
        # A different provider is still free to start immediately.
        assert service.gateway_delay(ysp[0]) == 0
        assert service.gateway_delay(proxy[0]) == 0

        # 3. Two providers progress in parallel instead of serialising behind each other.
        clock.now = 5000.0
        service.gateway_windows.clear()
        marks = []
        for i in range(3):
            take(clock, migu[i], marks)
            take(clock, ysp[i], marks)
        span = marks[-1] - marks[0]
        assert span <= 6, span

        # 4. The per-provider budget stays under the measured trigger.
        per_group = service.PROBE_GROUP_MAX / service.PROBE_WINDOW
        assert per_group <= 0.34, per_group
        assert service.PROBE_GROUP_MAX < 6, '上游 6 个不同频道触发限流'

    print(f'PASS: 按 provider 分组计数（咪咕/央视频/本地代理/host 独立），单组 {service.PROBE_GROUP_MAX} 个/'
          f'{service.PROBE_WINDOW:g} 秒低于上游 6 个阈值，组间并行推进互不占用。')


if __name__ == '__main__':
    main()
