"""更新计划（仅订阅更新间隔）与检测计划（更新后检测 + 定时检测）；对外访问地址。"""
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import service
from catalog import qualification_policy
from diagnostics import runtime_timezone


def stamp(text):
    tz = runtime_timezone()
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=tz).timestamp()


def local(epoch):
    return datetime.fromtimestamp(epoch, runtime_timezone()).strftime('%Y-%m-%d %H:%M')


def rule_checks():
    assert service.normalize_schedule_rule({'mode': 'interval', 'hours': 8}) == {'mode': 'interval', 'hours': 8}
    assert service.normalize_schedule_rule({'mode': 'interval', 'hours': 0}) == {'mode': 'off'}
    assert service.normalize_schedule_rule({'mode': 'off'}) == {'mode': 'off'}
    canonical = service.normalize_schedule_rule(
        {'mode': 'times', 'days': [4, 0, 0], 'times': ['18:00', '06:00', '06:00']})
    assert canonical == {'mode': 'times', 'days': [0, 4], 'times': ['06:00', '18:00']}, canonical
    invalid = [
        {'mode': 'times', 'days': [], 'times': ['06:00']},
        {'mode': 'times', 'days': [7], 'times': ['06:00']},
        {'mode': 'times', 'days': [True], 'times': ['06:00']},
        {'mode': 'times', 'days': [0], 'times': []},
        {'mode': 'times', 'days': [0], 'times': ['24:00']},
        {'mode': 'times', 'days': [0], 'times': ['6:00']},
        {'mode': 'times', 'days': [0], 'times': [600]},
        {'mode': 'interval', 'hours': 0.001},
        {'mode': 'interval', 'hours': 721},
        {'mode': 'weekly'},
        None,
    ]
    for rule in invalid:
        try:
            service.normalize_schedule_rule(rule)
        except ValueError:
            continue
        raise AssertionError(('invalid rule accepted', rule))

    base = stamp('2026-12-16 10:00')
    assert service.next_run({'mode': 'interval', 'hours': 0.5}, True, base) == base + 1800
    assert service.next_run({'mode': 'interval', 'hours': 8}, True, base) == base + 28800
    assert service.next_run({'mode': 'interval', 'hours': 8}, False, base) == 0
    assert service.next_run({'mode': 'off'}, True, base) == 0


def time_checks():
    daily = {'mode': 'times', 'days': [0, 1, 2, 3, 4, 5, 6], 'times': ['06:00', '18:00']}
    cases = [
        ('2026-12-16 10:00', '2026-12-16 18:00'),
        ('2026-12-16 05:59', '2026-12-16 06:00'),
        # Exactly at a scheduled second is already due; advance to the next slot.
        ('2026-12-16 18:00', '2026-12-17 06:00'),
    ]
    for start, expected in cases:
        got = service.next_run(daily, True, stamp(start))
        assert local(got) == expected, (start, local(got), expected)
    # Weekday-only schedule rolls over the weekend.
    weekdays = {'mode': 'times', 'days': [0, 1, 2, 3, 4], 'times': ['09:00']}
    assert local(service.next_run(weekdays, True, stamp('2026-12-18 10:00'))) == '2026-12-21 09:00'
    assert local(service.next_run(weekdays, True, stamp('2026-12-18 08:00'))) == '2026-12-18 09:00'
    weekend = {'mode': 'times', 'days': [5, 6], 'times': ['08:30']}
    assert local(service.next_run(weekend, True, stamp('2026-12-16 10:00'))) == '2026-12-19 08:30'
    # Disabled sources never get a due time.
    assert service.next_run(daily, False, stamp('2026-12-16 10:00')) == 0


def storage_checks():
    base = stamp('2026-12-16 10:00')
    with tempfile.TemporaryDirectory() as folder, patch.object(service, 'DATA', Path(folder)):
        service.init()
        inherit_id = service.edit('source', dict(name='inherit', kind='playlist',
                                                 url='https://example.invalid/inherit', priority=1))
        custom_id = service.edit('source', dict(name='custom', kind='playlist',
                                                url='https://example.invalid/custom', priority=2,
                                                schedule={'mode': 'interval', 'hours': 2}))
        with service.db() as c:
            rows = {r['id']: dict(r) for r in c.execute('select * from sources')}
        assert rows[inherit_id]['interval_hours'] is None and rows[inherit_id]['schedule'] is None
        assert rows[custom_id]['interval_hours'] == 2 and rows[custom_id]['schedule'] is None
        custom_due = rows[custom_id]['next_update']

        probe_rule = {'mode': 'times', 'days': [0, 2, 4], 'times': ['08:15', '20:45']}
        payload = dict(hours=3.5, probe_schedule=probe_rule, mode='merge', auto_probe=False, probe_mode='adaptive',
                       criteria='both', min_speed=100, min_height=720, logo_beauty='off',
                       relay_publish=False, public_base_url=' https://iptv.example.com/ ',
                       strict=False, realtime_margin=99, max_stall_ratio=0.9)
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', payload)
        with service.db() as c:
            cfg = service.config(c)
            rows = {r['id']: dict(r) for r in c.execute('select * from sources')}
        # Update plan is interval-only; 0 means off.
        assert cfg['minutes'] == 210 and cfg['schedule_effective'] == {'mode': 'interval', 'hours': 3.5}
        # Timed detection keeps its own interval / weekly schedule / off rule.
        assert cfg['probe_schedule_effective'] == probe_rule
        assert cfg['probe_next'] == service.next_run(probe_rule, True, base)
        assert cfg['public_base_url'] == 'https://iptv.example.com'
        assert cfg['public_base_declared'] == 'https://iptv.example.com'
        assert cfg['public_base_locked'] is False and cfg['public_base_env'] == ''
        # Diagnostics/activation options cannot be weakened by stale payload keys.
        assert cfg['strict'] is True and cfg['realtime_margin'] == 1.2 and cfg['max_stall_ratio'] == 0.0
        assert qualification_policy(cfg) == {'criteria': 'both', 'min_speed': 100, 'min_height': 720,
                                             'realtime_margin': 1.2, 'max_stall_ratio': 0.0}
        # Only inheriting sources are rescheduled; custom rules keep their own cadence.
        assert rows[inherit_id]['next_update'] == service.next_run({'mode': 'interval', 'hours': 3.5}, True, base)
        assert rows[custom_id]['next_update'] == custom_due

        # Saving unrelated settings keeps the stored timed-detection slot.
        probe_next = cfg['probe_next']
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {k: v for k, v in payload.items() if k != 'probe_schedule'})
        with service.db() as c:
            assert service.config(c)['probe_next'] == probe_next
            assert service.config(c)['probe_schedule_effective'] == probe_rule

        # Changing the timed-detection rule recalculates its next run.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**payload, 'probe_schedule': {'mode': 'interval', 'hours': 12}})
        with service.db() as c:
            cfg = service.config(c)
        assert cfg['probe_schedule_effective'] == {'mode': 'interval', 'hours': 12}
        assert cfg['probe_next'] == base + 12 * 3600
        # Turning timed detection off clears the due time.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**payload, 'probe_schedule': {'mode': 'off'}})
        with service.db() as c:
            cfg = service.config(c)
        assert cfg['probe_schedule_effective'] == {'mode': 'off'} and cfg['probe_next'] == 0

        # Public base URL: empty means automatic, invalid forms are rejected.
        for bad in ('ftp://example.com', 'https://user:pass@example.com', 'https://example.com/iptv',
                    'https://example.com/?a=1', 'https://example.com/#x', 'https://example.com:99999', 'not-a-url'):
            try:
                service.edit('settings', {**payload, 'public_base_url': bad})
            except ValueError:
                pass
            else:
                raise AssertionError(('invalid public base accepted', bad))
        with service.db() as c:
            assert service.config(c)['public_base_url'] == 'https://iptv.example.com'
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**{k: v for k, v in payload.items() if k != 'probe_schedule'}, 'public_base_url': ''})
        with service.db() as c:
            assert service.config(c)['public_base_url'] == ''
        # The separate "对外访问" save button submits only public_base_url and keeps other settings.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {'public_base_url': 'http://lan.example:8788/'})
        with service.db() as c:
            cfg = service.config(c)
        assert cfg['public_base_url'] == 'http://lan.example:8788'
        assert cfg['minutes'] == 210 and cfg['schedule_effective'] == {'mode': 'interval', 'hours': 3.5}
        assert cfg['probe_schedule_effective'] == {'mode': 'off'} and cfg['mode'] == 'merge'
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {'public_base_url': ''})
        with service.db() as c:
            cfg = service.config(c)
        assert cfg['public_base_url'] == '' and cfg['public_base_declared'] == '' and cfg['minutes'] == 210

        # Deployment PUBLIC_BASE_URL behaves like ADMIN_PASSWORD: overrides and locks the page value.
        with patch.object(service, 'PUBLIC_BASE_ENV', 'https://env.example.com'):
            with service.db() as c:
                cfg = service.config(c)
            assert cfg['public_base_locked'] is True
            assert cfg['public_base_env'] == 'https://env.example.com'
            assert cfg['public_base_declared'] == 'https://env.example.com'
            assert cfg['public_base_url'] == ''
            try:
                service.edit('settings', {'public_base_url': 'https://page.example.com'})
            except ValueError as exc:
                assert 'PUBLIC_BASE_URL' in str(exc)
            else:
                raise AssertionError('page value accepted while deployment-managed')
            with service.db() as c:
                assert service.config(c)['public_base_url'] == ''
            with patch.object(service.time, 'time', return_value=base):
                service.edit('settings', {'hours': 3.5})
            with service.db() as c:
                cfg = service.config(c)
            assert cfg['public_base_url'] == '' and cfg['minutes'] == 210
        with service.db() as c:
            cfg = service.config(c)
            assert cfg['minutes'] == 210 and cfg['public_base_locked'] is False and cfg['public_base_declared'] == ''

        # Per-source override mirrors the update plan: interval only, no weekly times.
        custom_rule = {'mode': 'interval', 'hours': 2.5}
        with patch.object(service.time, 'time', return_value=base):
            service.edit('source', dict(id=inherit_id, name='inherit', kind='playlist',
                                        url='https://example.invalid/inherit', priority=1,
                                        schedule=custom_rule))
        with service.db() as c:
            row = dict(c.execute('select * from sources where id=?', (inherit_id,)).fetchone())
        assert row['interval_hours'] == 2.5 and row['schedule'] is None
        assert row['next_update'] == service.next_run(custom_rule, True, base)
        # Weekly per-source schedules are rejected and leave the stored interval untouched.
        try:
            service.edit('source', dict(id=inherit_id, name='inherit', kind='playlist',
                                        url='https://example.invalid/inherit', priority=1,
                                        schedule={'mode': 'times', 'days': [1, 3], 'times': ['07:30']}))
        except ValueError:
            pass
        else:
            raise AssertionError('weekly source update plan accepted')
        with service.db() as c:
            row = dict(c.execute('select * from sources where id=?', (inherit_id,)).fetchone())
        assert row['interval_hours'] == 2.5 and row['schedule'] is None
        # Switching back to inherit clears the custom rule and follows the default again.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('source', dict(id=inherit_id, name='inherit', kind='playlist',
                                        url='https://example.invalid/inherit', priority=1,
                                        schedule=None))
        with service.db() as c:
            row = dict(c.execute('select * from sources where id=?', (inherit_id,)).fetchone())
        assert row['schedule'] is None and row['interval_hours'] is None
        assert row['next_update'] == service.next_run({'mode': 'interval', 'hours': 3.5}, True, base)

        # Source state toggle recomputes from the effective rule and disables when off.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('source-state', {'id': inherit_id, 'enabled': False})
            with service.db() as c:
                row = dict(c.execute('select * from sources where id=?', (inherit_id,)).fetchone())
            assert row['next_update'] == 0
            service.edit('source-state', {'id': inherit_id, 'enabled': True})
            with service.db() as c:
                row = dict(c.execute('select * from sources where id=?', (inherit_id,)).fetchone())
            assert row['next_update'] == service.next_run({'mode': 'interval', 'hours': 3.5}, True, base)

        # Legacy settings payload (`schedule` interval) maps to update interval; weekly is no longer accepted.
        legacy_interval = {k: v for k, v in payload.items() if k not in ('hours', 'probe_schedule')}
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**legacy_interval, 'schedule': {'mode': 'interval', 'hours': 2}})
        with service.db() as c:
            cfg = service.config(c)
            rows = {r['id']: dict(r) for r in c.execute('select * from sources')}
        assert cfg['minutes'] == 120 and cfg['schedule_effective'] == {'mode': 'interval', 'hours': 2}
        assert rows[inherit_id]['next_update'] == base + 2 * 3600
        try:
            service.edit('settings', {**legacy_interval, 'schedule': {'mode': 'times', 'days': [0], 'times': ['06:00']}})
        except ValueError:
            pass
        else:
            raise AssertionError('weekly update plan accepted')

        # 0 interval turns the default update plan off; custom sources keep their own schedule.
        custom_due = rows[custom_id]['next_update']
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**legacy_interval, 'hours': 0})
        with service.db() as c:
            cfg = service.config(c)
            rows = {r['id']: dict(r) for r in c.execute('select * from sources')}
        assert cfg['minutes'] == 0 and cfg['schedule_effective'] == {'mode': 'off'}
        assert rows[inherit_id]['next_update'] == 0
        assert rows[custom_id]['next_update'] == custom_due

        # Scheduled run advances a custom-interval source to the next future slot.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('source', dict(id=inherit_id, name='inherit', kind='playlist',
                                        url='https://example.invalid/inherit', priority=1,
                                        schedule={'mode': 'interval', 'hours': 0.5}))
        with service.db() as c:
            c.execute('update sources set next_update=1 where id=?', (inherit_id,))
        service.job.update(running=True, stop_queue=False, stop_line=False)
        with patch.object(service, 'refresh', return_value=({}, [])), patch.object(service.time, 'time', return_value=base):
            service.run('scheduled', None)
        assert not service.job['message'].startswith('任务中断'), service.job
        with service.db() as c:
            row = dict(c.execute('select * from sources where id=?', (inherit_id,)).fetchone())
        assert row['interval_hours'] == 0.5 and local(row['next_update']) == '2026-12-16 10:30', local(row['next_update'])

        # Invalid interval is rejected without touching the stored update plan.
        try:
            service.edit('source', dict(id=inherit_id, name='inherit', kind='playlist',
                                        url='https://example.invalid/inherit', priority=1,
                                        schedule={'mode': 'interval', 'hours': 0.001}))
        except ValueError:
            pass
        else:
            raise AssertionError('invalid source update plan accepted')
        with service.db() as c:
            after = dict(c.execute('select interval_hours,schedule from sources where id=?', (inherit_id,)).fetchone())
        assert after['interval_hours'] == 0.5 and after['schedule'] is None


def scheduler_checks():
    base = stamp('2026-12-16 10:00')
    with tempfile.TemporaryDirectory() as folder, patch.object(service, 'DATA', Path(folder)):
        service.init()
        payload = dict(hours=0, probe_schedule={'mode': 'interval', 'hours': 6}, mode='merge', auto_probe=False,
                       probe_mode='adaptive', criteria='both', min_speed=100, min_height=720,
                       logo_beauty='off', relay_publish=False)
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', payload)
        with service.db() as c:
            cfg = service.config(c)
        assert cfg['probe_next'] == base + 6 * 3600

        def make_due(stamp_value=1):
            with service.db() as c:
                current = service.config(c)
                service.save_config(c, {**current, 'probe_next': stamp_value})

        def tick():
            calls = []
            with patch.object(service, 'drain_refresh_queue', return_value=None), \
                 patch.object(service, 'start', side_effect=lambda action: calls.append(action)), \
                 patch.object(service.time, 'time', return_value=base):
                action = service.scheduler_tick()
            return action, calls

        service.job.update(running=False, probing=False)
        make_due()
        action, calls = tick()
        assert action == 'probe' and calls == ['probe'], (action, calls)
        with service.db() as c:
            cfg = service.config(c)
        assert cfg['probe_next'] == base + 6 * 3600
        action, calls = tick()
        assert action is None and calls == []

        # A running job defers the timed detection without losing its due time.
        make_due()
        service.job.update(running=True)
        action, calls = tick()
        assert action is None and calls == []
        with service.db() as c:
            assert service.config(c)['probe_next'] == 1
        service.job.update(running=False)

        # Weekly schedule advances to the next future slot after firing.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**payload, 'probe_schedule': {
                'mode': 'times', 'days': [0, 1, 2, 3, 4, 5, 6], 'times': ['06:00', '10:15', '18:00']}})
        make_due()
        action, calls = tick()
        assert action == 'probe' and calls == ['probe']
        with service.db() as c:
            cfg = service.config(c)
        assert local(cfg['probe_next']) == '2026-12-16 10:15', local(cfg['probe_next'])

        # Off rule clears any stale due time and never starts a timed probe.
        with patch.object(service.time, 'time', return_value=base):
            service.edit('settings', {**payload, 'probe_schedule': {'mode': 'off'}})
        make_due()
        action, calls = tick()
        assert action is None and calls == []
        with service.db() as c:
            assert service.config(c)['probe_next'] == 0


def public_base_checks():
    import app
    def handler(host):
        return SimpleNamespace(headers={'Host': host})
    declared = {'public_base_url': '', 'public_base_declared': 'https://iptv.example.com'}
    # LAN access keeps the LAN origin even when an external address is declared.
    assert app.public_base(handler('192.168.1.5:8788'), {'public_base_url': ''}) == 'http://192.168.1.5:8788'
    assert app.public_base(handler('192.168.1.5:8788'), declared) == 'http://192.168.1.5:8788'
    assert app.public_base(handler('localhost:8788'), declared) == 'http://localhost:8788'
    # Domain access that matches the declaration uses the canonical external address.
    assert app.public_base(handler('iptv.example.com'), declared) == 'https://iptv.example.com'
    assert app.public_base(handler('IPTV.EXAMPLE.COM:443'), declared) == 'https://iptv.example.com'
    assert app.public_base(handler('other.example.com'), declared) == 'http://other.example.com'
    with_port = {'public_base_url': '', 'public_base_declared': 'https://cctv.wozo.cc:59364'}
    assert app.public_base(handler('cctv.wozo.cc:59364'), with_port) == 'https://cctv.wozo.cc:59364'
    assert app.public_base(handler('cctv.wozo.cc'), with_port) == 'https://cctv.wozo.cc:59364'
    assert app.public_base(handler('cctv.wozo.cc:443'), with_port) == 'http://cctv.wozo.cc:443'
    # Env declaration wins over a saved page value, and LAN visits still stay local.
    env_declared = {'public_base_url': 'https://page.example.com', 'public_base_declared': 'https://env.example.com'}
    assert app.public_base(handler('env.example.com'), env_declared) == 'https://env.example.com'
    assert app.public_base(handler('page.example.com'), env_declared) == 'http://page.example.com'
    assert app.public_base(handler('192.168.1.5:8788'), env_declared) == 'http://192.168.1.5:8788'
    # Host allowlist matches host and port, rejects spoofing and LAN declarations.
    assert app.external_host_allowed('cctv.wozo.cc:59364', 'https://cctv.wozo.cc:59364')
    assert app.external_host_allowed('CCTV.WOZO.CC:59364', 'https://cctv.wozo.cc:59364')
    assert app.external_host_allowed('cctv.wozo.cc', 'https://cctv.wozo.cc:59364')
    assert not app.external_host_allowed('cctv.wozo.cc:443', 'https://cctv.wozo.cc:59364')
    assert not app.external_host_allowed('evil.example:59364', 'https://cctv.wozo.cc:59364')
    assert not app.external_host_allowed('cctv.wozo.cc:59364?x=1@evil.example', 'https://cctv.wozo.cc:59364')
    assert app.external_host_allowed('iptv.example.com', 'https://iptv.example.com')
    assert app.external_host_allowed('iptv.example.com:443', 'https://iptv.example.com')
    assert not app.external_host_allowed('iptv.example.com:444', 'https://iptv.example.com')
    assert app.external_host_allowed('203.0.113.9:8788', 'http://203.0.113.9:8788')
    assert not app.external_host_allowed('192.168.1.5:8788', 'http://192.168.1.5:8788')
    assert not app.external_host_allowed('localhost:8788', 'http://localhost:8788')
    assert not app.external_host_allowed('cctv.wozo.cc:59364', '')
    assert not app.external_host_allowed('example.com:abc', 'https://example.com')


if __name__ == '__main__':
    rule_checks()
    time_checks()
    storage_checks()
    scheduler_checks()
    public_base_checks()
    print('PASS: 更新计划仅保留更新间隔（0 关闭）；检测计划支持更新后检测与定时检测（间隔/时间表/关闭）并按时触发；对外访问地址保存校验、声明域名跨网准入、部署锁定与按访问方式生成链接前缀均生效。')
