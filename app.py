import base64
import binascii
import hmac
import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import time
import secrets
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs
from service import ROOT,DATA,LOCK,job,init,db,config,catalog,epg,selected,edit,start,scheduler,stop_probe,drain_refresh_queue,queue_source_refresh,source_rule
from catalog import export,xmltv_stamp
from catalog import xmlroot
import webplay
from service import logo_status
from logos import cached_image, image_route, cache_revision
from diagnostics import bind, event, exception as diagnostic_exception, route_id, runtime_timezone
import relay

HOST=os.getenv('BIND','127.0.0.1')
PORT=int(os.getenv('PORT','8788'))
PASSWORD=os.getenv('ADMIN_PASSWORD','')
LAN_NO_PASSWORD=os.getenv('LAN_NO_PASSWORD','1')=='1'
PUBLIC_ACCESS=os.getenv('ALLOW_PUBLIC_ACCESS')=='1'
AUTH_KEY=secrets.token_bytes(32)
verified_login=None
LAN_RANGES=tuple(map(ipaddress.ip_network,('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','169.254.0.0/16','fc00::/7','fe80::/10')))
FORMATS={'m3u':'application/vnd.apple.mpegurl','txt':'text/plain','json':'application/json','xml':'application/xml'}
PASSWORD_MIN_LENGTH=8

def _bounded_env_int(name,default,minimum):
    try:value=int(os.getenv(name,str(default)))
    except (TypeError,ValueError):value=default
    return max(minimum,value)

# Throttle failed management logins per source address (default: 5 failures / 5 minutes).
AUTH_MAX_FAILURES=_bounded_env_int('IPTV_AUTH_MAX_FAILURES',5,1)
AUTH_WINDOW_SECONDS=_bounded_env_int('IPTV_AUTH_WINDOW_SECONDS',300,1)
AUTH_FAILURES={}
AUTH_FAILURE_LOCK=threading.Lock()
# Data-plane safeguards stay generous for HLS/IPTV traffic and remain tunable per deployment.
REQUEST_TIMEOUT=_bounded_env_int('IPTV_REQUEST_TIMEOUT',30,1)
MAX_CONNECTIONS=_bounded_env_int('IPTV_MAX_CONNECTIONS',128,1)

def lan_address(value):
    try:
        ip=ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip,ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip=ip.ipv4_mapped
    return ip.is_loopback or any(ip in network for network in LAN_RANGES)

def published_relay(name):
    with db() as c:
        settings=config(c)
        if not settings.get('relay_publish'):return None
        for ch in selected(catalog(c),settings):
            for line in ch['lines']:
                if route_id(line['url'])==name and relay.needs_relay(line['url'],line.get('test')):
                    return line['url'],ch['name'],line.get('options',[])
    return None

def external_host_allowed(host,base):
    if not base or not host or '@' in host:return False
    try:
        target=urlsplit(base)
        incoming=urlsplit('//'+host)
        target_host=(target.hostname or '').rstrip('.').lower()
        incoming_host=(incoming.hostname or '').rstrip('.').lower()
        if not target_host or target_host!=incoming_host:return False
        if incoming.port is not None and incoming.port!=(target.port or (443 if target.scheme=='https' else 80)):return False
    except ValueError:return False
    # Only a non-LAN host name declared by the operator unlocks cross-network access;
    # LAN/localhost requests are already covered by local_request().
    return target_host!='localhost' and not lan_address(target_host)

def public_base(handler,settings=None):
    if settings is None:
        with db() as c:settings=config(c)
    declared=settings.get('public_base_declared')
    if declared is None:declared=settings.get('public_base_env') or settings.get('public_base_url') or ''
    declared=declared.strip().rstrip('/')
    host=handler.headers.get('Host','').strip() if handler is not None else ''
    # Visiting through the declared external host uses that canonical address (scheme/port);
    # LAN/localhost visits keep using the origin the client actually reached.
    if declared and external_host_allowed(host,declared):return declared
    if host:return ('http://'+host).rstrip('/')
    return declared or 'http://localhost'

class Handler(BaseHTTPRequestHandler):
    timeout=REQUEST_TIMEOUT
    server_version='iptv-studio'
    sys_version=''

    def version_string(self):
        return 'iptv-studio'

    def handle_one_request(self):
        self.request_started=time.monotonic()
        self.security_reason=None
        with bind(request_id=secrets.token_hex(4)):
            return super().handle_one_request()

    def log_request(self,code='-',size='-'):
        path=urlsplit(getattr(self,'path','')).path
        known=path if path in ('/health','/api/status','/api/state','/api/logs','/api/play','/api/play-media','/api/play-status','/api/job','/api/stop-probe') else '/其他请求'
        level='WARNING' if isinstance(code,int) and code>=400 and path not in ('/api/play','/api/play-media') else 'DEBUG'
        fields={'method':getattr(self,'command',''),'path':known,'http_status':code,
                'elapsed_ms':round((time.monotonic()-getattr(self,'request_started',time.monotonic()))*1000),
                'tip':'请检查访问权限或操作地址；持续失败时查看诊断日志' if level=='WARNING' else ''}
        reason=getattr(self,'security_reason',None)
        if reason:
            fields['reason']=reason
            fields['client_ip']=self.client_address[0]
        event('http.response',f'网页请求返回 HTTP {code}',level,**fields)

    def log_message(self,*args):
        # BaseHTTPRequestHandler otherwise prints raw query strings and every poll.
        pass

    def end_headers(self):
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Security-Policy',"frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Permissions-Policy','camera=(), microphone=(), geolocation=()')
        super().end_headers()

    def send(self,code,body,ctype,filename=None,headers=None):
        if isinstance(body,str): body=body.encode()
        self.send_response(code)
        self.send_header('Content-Type',ctype if ctype=='image/png' else ctype+'; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        if filename: self.send_header('Content-Disposition','attachment; filename="'+filename+'"')
        for name,value in (headers or {}).items(): self.send_header(name,value)
        self.end_headers()
        self.wfile.write(body)

    def deny(self,reason,code=403,body='访问被拒绝',headers=None):
        # Detailed denial reasons belong in server logs only; never echo them to clients.
        self.security_reason=f'{reason}（来源 {self.client_address[0]}）'
        self.send(code,body,'text/plain',headers=headers)

    def local_request(self):
        host=urlsplit('//'+self.headers.get('Host','')).hostname
        return lan_address(self.client_address[0]) and (host=='localhost' or lan_address(host))

    def allow_network(self):
        if PUBLIC_ACCESS or self.local_request():
            return True
        with db() as c:declared=config(c).get('public_base_declared','')
        if external_host_allowed(self.headers.get('Host',''),declared):
            return True
        self.deny('未配置对外访问地址' if not declared else '请求 Host 与对外访问地址不匹配')
        return False

    def auth_retry_after(self):
        key=self.client_address[0]
        now=time.monotonic()
        with AUTH_FAILURE_LOCK:
            entries=[stamp for stamp in AUTH_FAILURES.get(key,()) if now-stamp<AUTH_WINDOW_SECONDS]
            if entries:AUTH_FAILURES[key]=entries
            else:AUTH_FAILURES.pop(key,None)
            if len(entries)>=AUTH_MAX_FAILURES:
                return max(1,int(AUTH_WINDOW_SECONDS-(now-entries[0]))+1)
        return 0

    def auth_record_failure(self):
        key=self.client_address[0]
        now=time.monotonic()
        with AUTH_FAILURE_LOCK:
            entries=[stamp for stamp in AUTH_FAILURES.get(key,()) if now-stamp<AUTH_WINDOW_SECONDS]
            entries.append(now)
            AUTH_FAILURES[key]=entries
            if len(AUTH_FAILURES)>512:
                cutoff=now-AUTH_WINDOW_SECONDS
                for other,stamps in list(AUTH_FAILURES.items()):
                    kept=[stamp for stamp in stamps if stamp>=cutoff]
                    if kept:AUTH_FAILURES[other]=kept
                    else:AUTH_FAILURES.pop(other,None)

    def auth_clear_failures(self):
        with AUTH_FAILURE_LOCK:AUTH_FAILURES.pop(self.client_address[0],None)

    def auth(self,connection=None):
        global verified_login
        if connection is None:
            with db() as c: return self.auth(c)
        record=None if PASSWORD else connection.execute('select salt,verifier from admin_access where id=1').fetchone()
        if PASSWORD or record:
            retry=self.auth_retry_after()
            if retry:
                self.deny('管理台认证失败次数过多，已临时限制',code=429,body='请求过多，请稍后重试',headers={'Retry-After':str(retry)})
                return False
            header=self.headers.get('Authorization','')
            valid=False
            if header.startswith('Basic '):
                try:
                    user,separator,secret=base64.b64decode(header[6:],validate=True).partition(b':')
                except (ValueError,binascii.Error):
                    user=separator=secret=b''
                if user==b'admin' and separator and secret:
                    if PASSWORD:
                        valid=hmac.compare_digest(secret,PASSWORD.encode())
                    else:
                        salt,verifier=record
                        # Reuse a successful check for browser polling; changing the record invalidates it.
                        stamp=hmac.digest(AUTH_KEY,verifier+secret,'sha256')
                        valid=hmac.compare_digest(stamp,verified_login or b'')
                        if not valid:
                            valid=hmac.compare_digest(hashlib.pbkdf2_hmac('sha256',secret,salt,600000),verifier)
                            if valid: verified_login=stamp
            if valid:
                self.auth_clear_failures()
                return True
            if header:self.auth_record_failure()
            self.deny('管理台认证信息无效' if header else '未提供管理台认证凭据',code=401,body='需要登录',
                      headers={'WWW-Authenticate':'Basic realm="IPTV Hub", charset="UTF-8"'})
            return False
        elif not self.local_request():
            self.deny('管理台未设置访问密码，已拒绝跨网络访问')
            return False
        return True

    def do_GET(self):
        url=urlsplit(self.path)
        path=url.path
        try:
            if not self.allow_network(): return
            if path=='/health':
                self.send(200,'ok','text/plain'); return
            if re.fullmatch(r'/logos/auto/[0-9a-f]{64}/(?:off|light|dark|transparent)\.png',path):
                with db() as c:
                    channel=next((ch for ch in catalog(c) if image_route(ch['original_logo_candidates'],path.rsplit('/',1)[1][:-4])==path),None)
                    uploads={}
                    for candidate in channel['original_logo_candidates'] if channel else []:
                        if re.fullmatch(r'/logos/[0-9a-f]{64}\.png',candidate):
                            row=c.execute('select png from channel_logos where digest=? limit 1',(candidate[7:-4],)).fetchone()
                            if row:uploads[candidate]=row['png']
                if not channel:self.send(404,'没有此台标','text/plain');return
                try:
                    from service import fetch
                    data=cached_image(channel['original_logo_candidates'],path.rsplit('/',1)[1][:-4],DATA/'logo-cache',lambda address,limit:fetch(address,limit,timeout=8),lambda url:uploads[url])
                    self.send(200,data,'image/png')
                except (ValueError,OSError,KeyError):self.send(404,'台标暂时无法加载','text/plain')
                return
            if re.fullmatch(r'/logos/[0-9a-f]{64}\.png',path):
                with db() as c: row=c.execute('select png from channel_logos where digest=? limit 1',(path[7:-4],)).fetchone()
                if row:self.send(200,row[0],'image/png')
                else:self.send(404,'没有此台标','text/plain')
                return
            if path in ('/live.m3u','/live.txt','/live.json','/guide.xml'):
                kind=path.split('.')[-1]
                with db() as c:
                    c.execute('begin')
                    settings=config(c)
                    channels=list(selected(catalog(c),settings))
                    base=public_base(self,settings)
                    for ch in channels:
                        if ch['logo'].startswith('/logos/'):
                            ch['logo']=base.rstrip('/')+ch['logo']
                            ch['logo_candidates']=[ch['logo']]
                        for line in ch['lines']:
                            if settings.get('relay_publish') and relay.needs_relay(line['url'],line.get('test')):
                                line['url']=base.rstrip('/')+'/relay/'+route_id(line['url'])+'.m3u8'
                    content=epg(c,channels) if kind=='xml' else export(kind,channels,base.rstrip('/')+'/guide.xml')
                view=parse_qs(url.query).get('view',[''])[0] if kind=='m3u' else ''
                ctype=FORMATS[kind]
                if kind=='m3u' and view!='download':
                    accept=self.headers.get('Accept','').lower()
                    if view=='text' or 'text/html' in accept or ctype not in accept:
                        ctype='text/plain'
                self.send(200,content,ctype,'channels.m3u' if view=='download' else None); return
            relay_playlist=re.fullmatch(r'/relay/([0-9a-f]{12})\.m3u8',path)
            if relay_playlist:
                name=relay_playlist.group(1)
                found=published_relay(name)
                if not found:
                    self.send(404,'没有此中继或中继发布未开启','text/plain');return
                try:
                    relay.ensure(name,found[0],found[1],found[2])
                    data=relay.playlist(name,public_base(self)).encode()
                    self.send_response(200)
                    self.send_header('Content-Type','application/vnd.apple.mpegurl')
                    self.send_header('Content-Length',str(len(data)))
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Access-Control-Allow-Origin','*')
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError,ConnectionResetError):pass
                except Exception as exc:
                    self.send(502,json.dumps({'error':str(exc)}),'application/json')
                return
            relay_segment=re.fullmatch(r'/relay/([0-9a-f]{12})/(seg-\d+\.ts)',path)
            if relay_segment:
                name,filename=relay_segment.groups()
                found=published_relay(name)
                if not found:
                    self.send(404,'没有此中继或中继发布未开启','text/plain');return
                try:
                    target,item=relay.segment_path(name,filename)
                    webplay.serve_local(self,relay.session_stub(item),target,False)
                except FileNotFoundError:
                    self.send(404,'分片已更新，请重新请求清单','text/plain')
                except (BrokenPipeError,ConnectionResetError):pass
                except Exception as exc:
                    self.send(502,json.dumps({'error':str(exc)}),'application/json')
                return
            if not self.auth(): return
            if path=='/api/play-media':
                try: webplay.serve(self,parse_qs(url.query))
                except (BrokenPipeError,ConnectionResetError): pass
                except Exception as exc:
                    webplay.record_error(parse_qs(url.query),exc)
                    self.send(502,json.dumps(webplay.failure_details(exc)),'application/json')
                return
            if path=='/api/play-status':
                self.send(200,json.dumps(webplay.last_status(parse_qs(url.query).get('session',[''])[0])),'application/json')
                return
            if path in ('/','/ui.js','/style.css','/hls.min.js'):
                file=ROOT/({'/':'index.html','/ui.js':'ui.js','/style.css':'style.css','/hls.min.js':'hls.min.js'}[path])
                self.send(200,file.read_bytes(),mimetypes.guess_type(file.name)[0] or 'text/plain'); return
            with db() as c:
                c.execute('begin')
                if path=='/api/state':
                    hidden_groups={}
                    hidden_channels={}
                    hidden_items=[dict(r) for r in c.execute('select kind,name,url from hidden_items')]
                    logo_cache_rev=cache_revision(DATA/'logo-cache')
                    channels=catalog(c,hidden_groups,hidden_channels,hidden_items)
                    settings=config(c)
                    settings['next']=c.execute('select min(next_update) from sources where enabled and next_update>0').fetchone()[0] or 0
                    settings['public_base_effective']=public_base(self,settings)
                    active=list(selected(channels,settings))
                    sources=[dict(r) for r in c.execute("select id,name,kind,url,priority,enabled,last,updated,interval_hours,schedule,next_update from sources order by priority,id")]
                    for source in sources:
                        raw=source.pop('schedule',None)
                        custom=None
                        if raw:
                            try:custom=json.loads(raw)
                            except (ValueError,TypeError):custom=None
                        source['schedule_custom']=custom
                        source['schedule_inherit']=custom is None and source['interval_hours'] is None
                        source['schedule_effective']=source_rule({'interval_hours':source['interval_hours'],'schedule':raw},settings)
                    linked={}
                    for row in c.execute('select source_id,url from playlist_epg order by rowid'):
                        linked.setdefault(row['source_id'],[]).append(row['url'])
                    with LOCK:
                        pending={r['source_id']:r['version'] for r in c.execute('select source_id,version from source_refresh_queue')}
                        updating=job.get('running') and not job.get('probing')
                        active_source=job.get('active_source_id'),job.get('active_source_version')
                    for source in sources:
                        source['guide_urls']=linked.get(source['id'],[])
                        version=pending.get(source['id'])
                        source['pending_update']=bool(version and not (updating and active_source==(source['id'],version)))
                    res={'logo_cache_revision':logo_cache_rev,'timezone':runtime_timezone().key,'preview':os.getenv('STUDIO_PREVIEW')=='1','settings':settings,'channels':channels,'exported':len(active),'lines':sum(len(ch['lines']) for ch in active),
                         'sources':sources,'password_mode':'deployment' if PASSWORD else 'enabled' if c.execute('select 1 from admin_access').fetchone() else 'off',
                         'hidden_groups':hidden_groups,'hidden_channels':hidden_channels,
                         'hidden':hidden_items,
                         'rules':{r[0]:json.loads(r[1]) for r in c.execute('select * from rules')}}
                elif path=='/api/status':
                    with LOCK:
                        current={k:v for k,v in job.items() if not k.startswith('_')}
                    current['queued_sources']=[r['source_id'] for r in c.execute('select source_id from source_refresh_queue order by queued,source_id')]
                    res={'job':current,'logo_cache_revision':cache_revision(DATA/'logo-cache'),'logo_optimization':logo_status(),'logo_beauty':config(c).get('logo_beauty','off'),'log_id':c.execute('select max(id) from logs').fetchone()[0]}
                    if 'compact' not in parse_qs(url.query):
                        res['logs']=[dict(r) for r in c.execute('select id,ts,message from logs order by id desc limit 25')]
                elif path=='/api/logs':
                    kind=parse_qs(url.query).get('kind',['refresh'])[0]
                    res=[{**dict(r),**json.loads(r['details'])} for r in c.execute('select id,ts,message,details from logs where kind=? order by id desc limit 250',(kind,))]
                elif path=='/api/guide-options':
                    guides={}
                    for row in c.execute('select xml from epg_cache join active_epg using(url) order by priority,embedded,owner,position'):
                        root=xmlroot(row[0])
                        for ch in root.findall('channel'):
                            if ch.get('id'):guides.setdefault(ch.get('id'),ch.findtext('display-name') or ch.get('id'))
                        for prog in root.iterfind('programme'):
                            if prog.get('channel'):guides.setdefault(prog.get('channel'),prog.get('channel'))
                    for row in c.execute('select distinct e.name from eit_events e join sources s on s.id=e.source_id where s.enabled and e.stop>?',(int(time.time()),)):
                        guides.setdefault(row[0],row[0])
                    res=sorted(guides.items(),key=lambda item:(item[1],item[0]))
                elif path=='/api/guide':
                    channel=parse_qs(url.query).get('channel',[''])[0]
                    chosen=[ch for ch in catalog(c) if ch['name']==channel]
                    root=ET.fromstring(epg(c,chosen))
                    res=sorted([{'start':n.get('start'),'timestamp':xmltv_stamp(n.get('start')),'stop':n.get('stop'),'title':n.findtext('title','')} for n in root.findall('programme')],key=lambda v:v['timestamp'] or 0)
                else:
                    self.send(404,'没有此页面','text/plain');return
            self.send(200,json.dumps(res,ensure_ascii=False),'application/json')
        except (BrokenPipeError,ConnectionResetError): pass
        except Exception as exc:
            diagnostic_exception('http.error','处理网页请求时发生内部错误',exc)
            self.send(500,'服务内部错误，请查看同一时间的运行日志','text/plain')

    def do_POST(self):
        try:
            if not self.allow_network() or not self.auth(): return
            origin=self.headers.get('Origin')
            if origin and urlsplit(origin).netloc!=self.headers.get('Host'):
                self.send(403,'请求来源不匹配','text/plain');return
            if self.headers.get_content_type()!='application/json': raise ValueError('需要 JSON 请求')
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=(2800000 if self.path=='/api/channel-logo' else 262144): raise ValueError('请求大小无效')
            payload=json.loads(self.rfile.read(n))
            if not isinstance(payload,dict): raise ValueError('无效请求')
            if self.path=='/api/play':
                with db() as c:
                    line=next(({**r,'line_name':f'线路{index}'} for ch in catalog(c) if ch['name']==payload.get('name') for index,r in enumerate(ch['lines'],1) if r['url']==payload.get('url')),None)
                if line is None: raise ValueError('没有此频道线路，请刷新频道目录')
                try: result=webplay.new_session({**line,'channel':payload.get('name','')})
                except Exception as exc:
                    self.send(502,json.dumps(webplay.failure_details(exc)),'application/json');return
                self.send(200,json.dumps(result),'application/json');return
            elif self.path=='/api/close-play':
                webplay.close_session(str(payload.get('session','')))
            elif self.path=='/api/access-password':
                if PASSWORD:
                    self.send(403,'访问密码由部署配置管理','text/plain');return
                value=payload.get('password')
                if not isinstance(value,str) or len(value.encode())>1024:
                    raise ValueError('密码无效或超过 1024 字节')
                if value and (len(value)<PASSWORD_MIN_LENGTH or not value.strip()):
                    raise ValueError(f'访问密码至少 {PASSWORD_MIN_LENGTH} 位，且不能全为空格')
                if not value and not self.local_request():
                    self.deny('仅允许在局域网内关闭访问密码')
                    return
                with db() as c:
                    c.execute('begin immediate')
                    if not self.auth(c):return
                    if value:
                        salt=secrets.token_bytes(16)
                        verifier=hashlib.pbkdf2_hmac('sha256',value.encode(),salt,600000)
                        c.execute('insert or replace into admin_access values(1,?,?)',(salt,verifier))
                    else:
                        c.execute('delete from admin_access')
            elif self.path=='/api/job':
                if payload['action']=='refresh' and payload.get('source_id') is not None:
                    if payload.get('url') is not None or payload.get('urls') is not None:raise ValueError('请选择一个有效订阅进行更新')
                    started=queue_source_refresh(payload['source_id'])
                    self.send(200,json.dumps({'ok':True,'refresh_started':started,'refresh_queued':not started}),'application/json');return
                start(payload['action'],payload.get('url'),payload.get('urls'),payload.get('source_id'))
            elif self.path=='/api/stop-probe': stop_probe(payload.get('run_id'),payload.get('url'))
            elif self.path=='/api/source':
                # Commit the saved source before the worker reads it; reserve the task
                # under the same lock so a scheduler tick cannot take its slot.
                with LOCK:
                    source_id=edit('source',payload,queue_refresh=True)
                    started=drain_refresh_queue()==source_id
                self.send(200,json.dumps({'ok':True,'source_id':source_id,'refresh_started':started,'refresh_queued':not started}),'application/json');return
            elif self.path in ('/api/clear-logs','/api/settings','/api/source-state','/api/delete','/api/channel','/api/channel-logo','/api/channels','/api/route','/api/routes','/api/hide-routes','/api/restore-routes','/api/hide-channels','/api/visibility'):
                edit(self.path.split('/')[-1],payload)
            else:
                self.send(404,'未知操作','text/plain');return
            self.send(200,'{"ok":true}','application/json')
        except (ValueError,KeyError,TypeError) as exc: self.send(400,str(exc),'text/plain')
        except (BrokenPipeError,ConnectionResetError): pass
        except Exception as exc:
            diagnostic_exception('http.error','处理操作时发生内部错误',exc)
            self.send(500,'服务内部错误，请查看同一时间的运行日志','text/plain')

class LimitedHTTPServer(ThreadingHTTPServer):
    # Bounded threads protect the service from connection floods and slow clients.
    daemon_threads=True
    request_queue_size=max(64,MAX_CONNECTIONS)
    max_connections=MAX_CONNECTIONS

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self._slots=threading.BoundedSemaphore(self.max_connections)

    def process_request(self,request,client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request,client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self,request,client_address):
        try:
            super().process_request_thread(request,client_address)
        finally:
            self._slots.release()

if __name__=='__main__':
    init()
    if not PASSWORD and not LAN_NO_PASSWORD and HOST not in ('localhost','127.0.0.1','::1'):
        key=DATA/'admin-password'
        if not key.exists(): key.write_text(secrets.token_urlsafe(20),encoding='utf-8')
        PASSWORD=key.read_text(encoding='utf-8').strip()
        if not PASSWORD: raise ValueError('管理员密码为空')
        event('server.password','已生成管理员密码文件，请在本机数据目录查看')
    if PASSWORD and (len(PASSWORD)<PASSWORD_MIN_LENGTH or not PASSWORD.strip()):
        event('server.password','部署配置的管理密码少于 8 位，建议使用更强的密码','WARNING')
    server=LimitedHTTPServer((HOST,PORT),Handler)
    if os.getenv('STUDIO_PREVIEW')!='1':
        threading.Thread(target=scheduler,daemon=True).start()
    drain_refresh_queue()
    event('server.started',f'频谱已启动，访问 http://{HOST}:{PORT}',listen=f'http://{HOST}:{PORT}',scheduler=os.getenv('STUDIO_PREVIEW')!='1',log_level=os.getenv('IPTV_LOG_LEVEL','INFO'),log_format=os.getenv('IPTV_LOG_FORMAT','text'))
    server.serve_forever()
