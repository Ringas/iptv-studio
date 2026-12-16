"""设置页：布局分区、开关与独立保存；已移除的选项不再出现。"""
from html.parser import HTMLParser
from pathlib import Path


class Check(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack=[];self.inputs={};self.ids=set();self.headings=[];self.elements={}

    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if 'id' in attrs:self.ids.add(attrs['id'])
        if attrs.get('class')=='pref-switch':
            self.inputs[attrs['id']]=(attrs,list(self.stack))
        if tag=='h2' and attrs.get('id'):
            self.headings.append(attrs['id'])
        if attrs.get('id'):
            self.elements[attrs['id']]={'tag':tag,'attrs':attrs,'ancestors':[dict(a) for _,a in self.stack]}
        if tag not in ('input','meta','link','br','img','hr','source'):
            self.stack.append((tag,attrs))

    def handle_endtag(self,tag):
        if tag in [t for t,_ in self.stack]:
            index=len(self.stack)-1-[t for t,_ in self.stack][::-1].index(tag)
            del self.stack[index:]


check=Check();html=Path('index.html').read_text();check.feed(html)
assert set(check.inputs)=={'autoProbe','relayPublish'}, check.inputs
for attrs,ancestors in check.inputs.values():
    assert 'label' not in [tag for tag,_ in ancestors]
    assert attrs['role']=='switch' and attrs['type']=='checkbox'
    assert attrs['aria-labelledby'] in check.ids and attrs['aria-describedby'] in check.ids
# Automatic activation and stall tolerance are fixed behaviour; realtime margin is fixed too.
for removed in ('strictMode','realtimeMargin','maxStall'):
    assert removed not in check.ids, removed

# Update plan and detection plan are independent panels; "更新后检测" belongs to the update plan.
assert check.headings[:8]==['updateTitle','probePlanTitle','probeTitle','displayTitle','publishOverviewTitle','publishTitle','publicTitle','accessTitle'], check.headings
assert html.count('id="probePlanTitle"')==1 and html.index('id="updateTitle"')<html.index('id="probePlanTitle"')
update_section=check.elements['autoProbe']['ancestors']
assert any(a.get('aria-labelledby')=='updateTitle' for a in update_section)
probe_section=check.elements['probeScheduleMode']['ancestors']
assert any(a.get('aria-labelledby')=='probePlanTitle' for a in probe_section)
assert not any(a.get('aria-labelledby')=='updateTitle' for a in probe_section)
# Settings panels on both sides share the main form; "对外访问" has its own form and save button.
for control in ('publishMode','relayPublish'):
    assert check.elements[control]['attrs'].get('form')=='schedule', control
assert any(a.get('id')=='schedule' for a in check.elements['logoBeauty']['ancestors'])
assert check.elements['publicBaseForm']['tag']=='form'
assert check.elements['savePublicBase']['attrs'].get('type')=='submit'
assert not any(a.get('id')=='schedule' for a in check.elements['publicBaseForm']['ancestors'])
assert check.elements['publicBaseForm']['attrs'].get('class','').split()>=['pref-panel'] or 'pref-panel' in check.elements['publicBaseForm']['attrs'].get('class','').split()
# 保存设置 sits directly under 频道展示 inside the main form, with a plain inline status only.
save_markup=html.split('class="pref-save"',1)[1].split('</div>',1)[0]
assert '保存设置' in save_markup and 'pref-save-hint' not in html
assert any(a.get('id')=='schedule' for a in check.elements['saveSettings']['ancestors'])
assert check.elements['saveSettings']['attrs'].get('class')=='primary'
assert check.elements['schedule']['attrs'].get('class')=='settings-main'
# No standalone hint copy left; the dirty prompt is produced by the settings script.
ui=Path('ui.js').read_text()
assert "有未保存的更改" in ui and 'pref-save-hint' not in ui
# Right column order: 发布与订阅 → 线路发布 → 对外访问 → 访问控制.
assert html.index('id="publishOverviewTitle"')<html.index('id="publishTitle"')<html.index('id="publicTitle"')<html.index('id="accessTitle"')
# Shared control geometry: side-form save buttons join the 36px button system, selects share one custom arrow.
css=Path('style.css').read_text()
assert '.side-form-actions button,.pref-save button' in css
assert '#settings select{appearance:none' in css
assert '.pref-save{display:flex;align-items:center;justify-content:flex-end' in css
# Source management mirrors the interval-only update plan.
assert '<option value="times">按时间表</option>' not in ui.split("name=\"frequency\"",1)[1].split('</select>',1)[0]
assert 'source_day' not in ui and 'sourceTimeList' not in ui and 'addSourceTime' not in ui
assert 'name=\"frequency\"' in ui and '自定义更新间隔' in ui
ui_public='public_base_locked' in ui and 'PUBLIC_BASE_URL' in ui and '留空自动' not in html and '留空自动' not in ui
assert ui_public
assert 'TZ:' not in Path('compose.yaml').read_text()
assert 'TZ=Asia/Shanghai' in Path('Dockerfile').read_text()
print('通过：设置分区左右均衡、更新/检测计划独立、更新后检测归更新计划、对外访问独立保存、开关与辅助名称保留、默认 Compose 时区检查通过')
