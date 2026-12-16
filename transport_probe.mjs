import {spawn} from 'node:child_process';
import dgram from 'node:dgram';
import {isIPv4} from 'node:net';
import {pathToFileURL} from 'node:url';
import {decodeFrames} from './playback.mjs';

const CAP = 32 * 1024 * 1024;
const now = () => performance.now() / 1000;
const round = value => Math.round(value * 100) / 100;
const TRANSPORTS = new Set(['udp', 'rtp', 'rtsp', 'rtmp', 'rtmps', 'http', 'https']);

function safeUrl(address) {
  try {
    const url = new URL(address);
    if (url.username || url.password) {
      url.username = '***';
      url.password = '***';
    }
    return url.toString();
  } catch {
    return '[地址]';
  }
}

function policy() {
  let value = {};
  try { value = JSON.parse(process.env.IPTV_PROBE_POLICY || '{}') || {}; } catch {}
  const criteria = ['speed', 'resolution', 'both'].includes(value.criteria) ? value.criteria : 'both';
  const rawSpeed = Number(value.min_speed);
  const rawHeight = Number(value.min_height);
  return {
    criteria,
    min_speed: Number.isFinite(rawSpeed) ? rawSpeed : 100,
    min_height: Number.isFinite(rawHeight) ? rawHeight : 720
  };
}

function progress(enabled, phase, seconds, speed) {
  if (!enabled) return;
  const row = {sample: true, phase, seconds: round(seconds || 0)};
  if (Number.isFinite(speed)) row.speed = round(speed);
  console.log(JSON.stringify(row));
}

export class TSCollector {
  constructor(cap = CAP) {
    this.cap = cap;
    this.bytes = 0;
    this.chunks = [];
    this.tail = Buffer.alloc(0);
  }
  add(data) {
    if (!data.length || this.bytes >= this.cap) return;
    const buffer = this.tail.length ? Buffer.concat([this.tail, data]) : data;
    const kept = [];
    let index = 0;
    while (index + 188 <= buffer.length && this.bytes + 188 <= this.cap) {
      if (buffer[index] === 0x47 && (index + 188 >= buffer.length || buffer[index + 188] === 0x47)) {
        kept.push(Buffer.from(buffer.subarray(index, index + 188)));
        this.bytes += 188;
        index += 188;
      } else index += 1;
    }
    if (kept.length) this.chunks.push(...kept);
    this.tail = Buffer.from(buffer.subarray(Math.max(index, buffer.length - 187)));
  }
  result() {
    return Buffer.concat(this.chunks);
  }
}

export function stripRtp(packet) {
  if (packet.length < 12 || (packet[0] >> 6) !== 2) return Buffer.alloc(0);
  let start = 12 + 4 * (packet[0] & 15);
  if (packet[0] & 16) {
    if (start + 4 > packet.length) return Buffer.alloc(0);
    start += 4 + 4 * packet.readUInt16BE(start + 2);
  }
  if (start >= packet.length) return Buffer.alloc(0);
  return packet.subarray(start, packet.length - (packet[0] & 32 ? packet.at(-1) : 0));
}

// Keep HTTP request headers consistent with the HLS/playback probe: only safe,
// explicitly allowed names are passed to FFmpeg, never arbitrary player options.
export function requestHeaders() {
  const headers = {};
  const names = {'user-agent': 'user-agent', 'referrer': 'referer', 'referer': 'referer', 'origin': 'origin'};
  let options = [];
  try { options = JSON.parse(process.env.IPTV_PROBE_OPTIONS || '[]') || []; } catch { options = []; }
  const apply = (name, value) => {
    const key = names[String(name || '').toLowerCase()];
    if (key && value && !/[\r\n]/.test(value)) headers[key] = value;
  };
  for (const option of options) {
    const vlc = String(option).match(/^#EXTVLCOPT:http-([\w-]+)=(.*)$/i);
    if (vlc) apply(vlc[1], vlc[2]);
    const kodi = String(option).match(/^#KODIPROP:inputstream\.adaptive\.(stream|common|manifest)_headers=(.*)$/i);
    if (kodi) for (const [name, value] of new URLSearchParams(kodi[2])) apply(name, value);
  }
  return headers;
}

export function buildArgs(url, seconds, method = 'quick') {
  const parsed = new URL(url);
  const scheme = parsed.protocol.slice(0, -1).toLowerCase();
  if (!TRANSPORTS.has(scheme)) throw new Error('该协议不支持 FFmpeg 传输探测');
  let address = url;
  const local = process.env.IPTV_TRANSPORT_LOCAL_ADDR || '';
  if (local && (scheme === 'udp' || scheme === 'rtp')) {
    parsed.searchParams.set('localaddr', local);
    address = parsed.toString();
  }
  const args = [
    '-hide_banner', '-loglevel', 'error', '-nostdin',
    '-rw_timeout', String(Math.ceil(seconds * 1000 * 1000)),
    '-analyzeduration', '2000000', '-probesize', '2000000'
  ];
  if (scheme === 'rtsp') args.push('-rtsp_transport', 'tcp');
  if (scheme === 'rtmp' || scheme === 'rtmps') args.push('-rtmp_live', 'live');
  if (scheme === 'http' || scheme === 'https') {
    const headers = requestHeaders();
    if (headers['user-agent']) args.push('-user_agent', headers['user-agent']);
    if (headers.referer) args.push('-referer', headers.referer);
    if (headers.origin) args.push('-headers', `Origin: ${headers.origin}\r\n`);
  }
  args.push('-i', address, '-t', String(seconds), '-map', '0:v:0', '-c', 'copy', '-f', 'mpegts', 'pipe:1');
  return {args, address, scheme};
}

async function collectDatagrams(url, seconds, enabled) {
  const target = new URL(url);
  if (!isIPv4(target.hostname) || !Number(target.port)) throw new Error('UDP/RTP 地址需要 IPv4 主机和端口');
  const firstOctet = Number(target.hostname.split('.')[0]);
  const multicast = firstOctet >= 224 && firstOctet <= 239;
  const local = process.env.IPTV_TRANSPORT_LOCAL_ADDR || (multicast ? '0.0.0.0' : '0.0.0.0');
  const started = now();
  const collector = new TSCollector();
  const socket = dgram.createSocket({type: 'udp4', reuseAddr: true});
  let first = null, last = null, stalls = 0, stallSeconds = 0, resolved = false, timer, ticker;
  const finish = () => {
    if (resolved) return;
    resolved = true;
    clearTimeout(timer);
    clearInterval(ticker);
    try { socket.close(); } catch {}
  };
  timer = setTimeout(finish, seconds * 1000 + 1500);
  ticker = setInterval(() => {
    const speed = first === null ? 0 : collector.bytes / ((now() - started) * 1000);
    progress(enabled, first === null ? '等待组播数据' : '采样中', now() - started, speed);
  }, 1000);
  socket.on('error', () => finish());
  socket.on('message', (packet, peer) => {
    if (!multicast && target.hostname !== '0.0.0.0' && peer.address !== target.hostname) return;
    const data = target.protocol === 'rtp:' ? stripRtp(packet) : packet;
    if (!data.length) return;
    const stamp = now();
    if (first === null) {
      first = stamp;
      progress(enabled, '已接入，开始采样', stamp - started);
    } else if (stamp - last > 1) {
      stalls += 1;
      stallSeconds += stamp - last;
    }
    last = stamp;
    collector.add(data);
    if (collector.bytes >= CAP) finish();
  });
  await new Promise(resolve => {
    socket.bind(Number(target.port), local, () => {
      if (multicast) {
        try { socket.addMembership(target.hostname, local); } catch { finish(); }
      }
    });
    socket.once('close', resolve);
  });
  return {
    data: collector.result(),
    bytes: collector.bytes,
    started,
    first,
    last,
    stalls,
    stallSeconds,
    stderr: collector.bytes ? '' : '未收到可验证的 UDP/RTP 媒体包',
    protocol: target.protocol.slice(0, -1).toLowerCase(),
    url,
    killed: false
  };
}

async function collectFfmpeg(url, seconds, method, enabled) {
  const {args, scheme} = buildArgs(url, seconds, method);
  const started = now();
  const child = spawn(process.env.FFMPEG_BIN || 'ffmpeg', args, {windowsHide: true, stdio: ['ignore', 'pipe', 'pipe']});
  const chunks = [];
  let bytes = 0, first = null, last = null, stalls = 0, stallSeconds = 0, stderr = '', killed = false;
  const capTimer = setTimeout(() => { killed = true; child.kill('SIGKILL'); }, (seconds + 8) * 1000);
  const ticker = setInterval(() => {
    const speed = first === null ? 0 : bytes / ((now() - started) * 1000);
    progress(enabled, first === null ? '连接上游' : '采样中', now() - started, speed);
  }, 1000);
  child.stdout.on('data', data => {
    const stamp = now();
    if (first === null) {
      first = stamp;
      progress(enabled, '已接入，开始采样', stamp - started);
    } else if (stamp - last > 1) {
      stalls += 1;
      stallSeconds += stamp - last;
    }
    last = stamp;
    bytes += data.length;
    if (bytes + data.length <= CAP) chunks.push(data);
  });
  child.stderr.on('data', data => { stderr = (stderr + data.toString()).slice(-4000); });
  await new Promise(resolve => {
    child.on('error', resolve);
    child.on('close', resolve);
  });
  clearTimeout(capTimer);
  clearInterval(ticker);
  return {
    data: Buffer.concat(chunks),
    bytes,
    started,
    first,
    last,
    stalls,
    stallSeconds,
    stderr,
    protocol: scheme,
    url,
    killed
  };
}

function evidenceFor(sample, decoded, continuous, advanced) {
  return {
    entry: {state: sample.first === null ? 'not_verified' : 'passed'},
    manifest: {state: 'not_applicable'},
    media: {state: sample.bytes ? 'passed' : 'not_verified'},
    decode: decoded
      ? {state: 'passed', frames: decoded.frames, pts: decoded.pts, pts_advanced: decoded.pts_advanced}
      : {state: 'not_verified'},
    live: {state: continuous ? (advanced ? 'passed' : 'not_verified') : (sample.bytes && decoded ? 'passed' : 'not_verified')}
  };
}

function failure(sample, message, retryable, inconclusive, method, enabled) {
  progress(enabled, '解码验证', sample.last ? sample.last - sample.started : now() - sample.started);
  return {
    method,
    status: '未能验证',
    quality: '未能验证',
    retryable,
    inconclusive,
    note: [message],
    evidence: evidenceFor(sample, null, method === 'continuous', false),
    seconds: method === 'continuous' ? round(now() - sample.started) : 8,
    sample_seconds: round(now() - sample.started),
    speed: null,
    startup: sample.first === null ? null : round(sample.first - sample.started),
    bytes: sample.bytes,
    stalls: sample.stalls,
    stall_seconds: round(sample.stallSeconds),
    transport: sample.protocol,
    transport_url: safeUrl(sample.url || ''),
    transport_error: sample.stderr.slice(-300)
  };
}

export async function probeTransport(argv = process.argv.slice(2)) {
  const url = argv[0];
  if (!url) throw new Error('缺少直播地址');
  const parsed = new URL(url);
  const scheme = parsed.protocol.slice(0, -1).toLowerCase();
  if (!TRANSPORTS.has(scheme)) throw new Error('不支持的传输协议：' + scheme);
  const flag = argv.find(value => ['--quick', '--continuous', '--pipeline'].includes(value));
  const requested = flag ? flag.slice(2) : 'legacy';
  const continuous = requested === 'continuous' || requested === 'pipeline';
  const method = continuous ? 'continuous' : 'quick';
  const pipeline = requested === 'pipeline';
  const enabled = argv.includes('--progress');
  const override = Number(process.env.IPTV_TRANSPORT_PROBE_SECONDS);
  const seconds = Number.isFinite(override) && override > 0 ? override : (continuous ? 24 : 8);
  const sample = ['udp', 'rtp'].includes(scheme)
    ? await collectDatagrams(url, seconds, enabled)
    : await collectFfmpeg(url, seconds, requested, enabled);
  const elapsed = Math.max(0.001, (sample.last || now()) - sample.started);
  const note = ['传输协议 ' + scheme.toUpperCase()];
  if (!sample.bytes) {
    const text = sample.stderr.toLowerCase();
    if (/401|403|454|auth|authentication|denied/.test(text)) {
      note.push('上游鉴权失败，未能验证');
      return failure(sample, note.join('；'), false, false, method, enabled);
    }
    note.push(/refused|connection reset|no route/.test(text) ? '连接被拒绝或不可达，未能验证' : '连接超时或未收到媒体数据，未能验证');
    return failure(sample, note.join('；'), true, true, method, enabled);
  }
  progress(enabled, '解码验证', elapsed);
  let decoded = null;
  try {
    decoded = await decodeFrames(sample.data, continuous);
  } catch (error) {
    note.push(error.message || '已收到数据但未解出视频帧');
  }
  if (!decoded) {
    return failure(sample, note.join('；'), true, true, method, enabled);
  }
  const speed = round(sample.bytes / (elapsed * 1000));
  const advanced = continuous && sample.first !== null && sample.last - sample.first >= Math.max(2, seconds * 0.5) && sample.stalls === 0;
  const settings = policy();
  const speedOk = settings.criteria !== 'resolution' && speed > settings.min_speed;
  const heightOk = settings.criteria !== 'speed' && (decoded.resolution?.height || 0) >= settings.min_height;
  const qualified = settings.criteria === 'speed' ? speedOk : settings.criteria === 'resolution' ? heightOk : speedOk && heightOk;
  if (sample.stalls) note.push('采样期间出现 ' + sample.stalls + ' 次短暂停顿');
  if (sample.killed) note.push('采样达到上限，证据仅覆盖已接收部分');
  const result = {
    method,
    status: qualified ? '保留' : '未过门槛',
    quality: sample.stalls ? '可播但不稳' : '流畅',
    speed,
    seconds: continuous ? round(elapsed) : 8,
    sample_seconds: round(elapsed),
    resolution: decoded.resolution,
    advanced,
    opening: sample.first === null ? undefined : '直连可播',
    startup: round(sample.first - sample.started),
    play_seconds: round(sample.last - sample.first),
    stalls: sample.stalls,
    stall_seconds: round(sample.stallSeconds),
    bytes: sample.bytes,
    note,
    retryable: false,
    evidence: evidenceFor(sample, decoded, continuous, advanced),
    transport: scheme,
    transport_url: safeUrl(url)
  };
  if (pipeline) result.pipeline = true;
  return result;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  probeTransport(process.argv.slice(2))
    .then(result => console.log(JSON.stringify(result)))
    .catch(error => console.log(JSON.stringify({
      method: 'quick',
      status: '未能验证',
      quality: '未能验证',
      retryable: true,
      inconclusive: true,
      note: [error.message || '探测器异常'],
      evidence: {entry: {state: 'not_verified'}, manifest: {state: 'not_applicable'}, media: {state: 'not_verified'}, decode: {state: 'not_verified'}, live: {state: 'not_verified'}}
    })));
}
