"""停用语义验证：不达标即停用；只有重新测试通过才恢复启用。"""
import service
from catalog import assess, route_enabled

SETTINGS = {'strict': True, 'criteria': 'both', 'min_speed': 100, 'min_height': 720}


def runnable(speed=800, height=720):
    return {'speed': speed, 'seconds': 8, 'method': 'quick', 'quality': '流畅',
            'resolution': {'width': 1280, 'height': height}}


# 1. Availability first: a single explicit shortfall retires the route at once.
assert assess(runnable(speed=50), SETTINGS) == '速率未达标'
assert assess(runnable(height=480), SETTINGS) == '分辨率未达标'
assert assess(runnable(), SETTINGS) == '保留'

# 2. There is no "one free failure" buffer left in the settings or the result shape.
assert 'fail_threshold' not in service.DEFAULT
assert not hasattr(service, 'review_due'), '退避复检已移除'
sample = {'mode': 'auto', 'assessment': '速率未达标'}
assert route_enabled(sample, SETTINGS) is False
assert route_enabled({'mode': 'auto', 'assessment': '未能验证'}, SETTINGS) is False
assert route_enabled({'mode': 'auto', 'assessment': '保留'}, SETTINGS) is True
# A manual enable always wins, and a re-test that passes clears the manual override.
assert route_enabled({'mode': 'on', 'assessment': '速率未达标'}, SETTINGS) is True

# 3. Re-testing passes through the same assess entry, so a fixed route recovers.
assert assess(runnable(speed=2000), SETTINGS) == '保留'

print('PASS: 不达标立即停用；无连续失败缓冲、无退避复检；手动启用优先，重新测试通过即恢复。')
