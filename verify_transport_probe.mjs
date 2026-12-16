import assert from 'node:assert/strict';
import dgram from 'node:dgram';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {buildArgs, TSCollector, stripRtp} from './transport_probe.mjs';

const udp = buildArgs('udp://239.1.1.1:5004', 8, 'quick');
assert.equal(udp.scheme, 'udp');
assert(udp.args.includes('pipe:1'));
assert(udp.args.includes('-rw_timeout'));

process.env.IPTV_TRANSPORT_LOCAL_ADDR = '192.168.9.112';
const rtp = buildArgs('rtp://239.1.1.1:5004?ttl=2', 24, 'continuous');
const rtpInput = rtp.args[rtp.args.indexOf('-i') + 1];
assert(rtpInput.includes('localaddr=192.168.9.112'), rtpInput);
assert(rtpInput.includes('ttl=2'), rtpInput);
delete process.env.IPTV_TRANSPORT_LOCAL_ADDR;

const rtsp = buildArgs('rtsp://127.0.0.1:554/live', 8, 'quick');
assert(rtsp.args.includes('-rtsp_transport') && rtsp.args.includes('tcp'));
const rtmp = buildArgs('rtmp://127.0.0.1/live/stream', 8, 'quick');
assert(rtmp.args.includes('-rtmp_live'));
const httpTs = buildArgs('http://192.168.100.1:4022/udp/239.94.0.1:5140', 8, 'quick');
assert.equal(httpTs.scheme, 'http');
assert(httpTs.args.includes('-i'));

process.env.IPTV_PROBE_OPTIONS = JSON.stringify([
  '#EXTVLCOPT:http-user-agent=StudioProbe/1.0',
  '#EXTVLCOPT:http-referer=https://ref.example/live',
  '#EXTVLCOPT:http-origin=https://ref.example',
  '#EXTVLCOPT:http-cookie=secret=1',
  '#KODIPROP:inputstream.adaptive.stream_headers=Authorization: Bearer%20hidden'
]);
const flvArgs = buildArgs('http://127.0.0.1/live/stream.flv', 8, 'quick');
assert.equal(flvArgs.scheme, 'http');
assert.equal(flvArgs.args[flvArgs.args.indexOf('-user_agent') + 1], 'StudioProbe/1.0');
assert.equal(flvArgs.args[flvArgs.args.indexOf('-referer') + 1], 'https://ref.example/live');
assert.equal(flvArgs.args[flvArgs.args.indexOf('-headers') + 1], 'Origin: https://ref.example\r\n');
assert(flvArgs.args.indexOf('-user_agent') < flvArgs.args.indexOf('-i'), flvArgs.args.join(' '));
assert(!flvArgs.args.some(value => /secret|Authorization|Cookie/i.test(value)), flvArgs.args.join(' '));
const plainHttp = buildArgs('udp://239.1.1.1:5004', 8, 'quick');
assert(!plainHttp.args.includes('-user_agent') && !plainHttp.args.includes('-referer') && !plainHttp.args.includes('-headers'));
process.env.IPTV_PROBE_OPTIONS = '{bad json';
const brokenOptions = buildArgs('http://127.0.0.1/live/stream.flv', 8, 'quick');
assert(!brokenOptions.args.includes('-user_agent') && !brokenOptions.args.includes('-referer'));
delete process.env.IPTV_PROBE_OPTIONS;

const packet = Buffer.alloc(188, 0);
packet[0] = 0x47;
packet[1] = 0x40;
const second = Buffer.from(packet);
second[1] = 0x41;
const collector = new TSCollector();
collector.add(Buffer.concat([Buffer.from([1, 2, 3]), packet, second]));
assert.equal(collector.bytes, 376);
assert.equal(collector.result().length, 376);
assert.equal(collector.result()[0], 0x47);

const rtpPacket = Buffer.alloc(12 + 188);
rtpPacket[0] = 0x80;
packet.copy(rtpPacket, 12);
const stripped = stripRtp(rtpPacket);
assert.equal(stripped.length, 188);
assert.equal(stripped[0], 0x47);

async function udpFlow() {
  const probePort = dgram.createSocket('udp4');
  await new Promise(resolve => probePort.bind(0, '127.0.0.1', resolve));
  const port = probePort.address().port;
  probePort.close();
  const script = fileURLToPath(new URL('./transport_probe.mjs', import.meta.url));
  const child = spawn(process.execPath, [script, `udp://127.0.0.1:${port}`, '--progress', '--quick'], {
    env: {...process.env, IPTV_TRANSPORT_PROBE_SECONDS: '2'},
    stdio: ['ignore', 'pipe', 'ignore']
  });
  let stdout = '';
  child.stdout.on('data', data => { stdout += data.toString(); });
  const sender = dgram.createSocket('udp4');
  const packet = Buffer.alloc(188, 0);
  packet[0] = 0x47;
  await new Promise(resolve => sender.bind(0, '127.0.0.1', resolve));
  let ticks = 0;
  const timer = setInterval(() => {
    sender.send(packet, port, '127.0.0.1');
    if (++ticks >= 40) clearInterval(timer);
  }, 40);
  await new Promise(resolve => child.on('close', resolve));
  clearInterval(timer);
  sender.close();
  const rows = stdout.trim().split('\n').map(line => JSON.parse(line));
  const result = rows.filter(row => !row.sample).at(-1);
  assert.equal(result.transport, 'udp', JSON.stringify(result));
  assert(rows.some(row => row.sample), '缺少进度事件');
  assert(result.bytes > 0, JSON.stringify(result));
  assert.equal(result.evidence.media.state, 'passed', JSON.stringify(result));
  assert(result.inconclusive, '无有效视频帧应保留为未能验证');
}
await udpFlow();

console.log('PASS: FFmpeg 参数按协议构造；HTTP 请求头安全透传；UDP/RTP TS 收集正确；真实 UDP 流程输出完整证据。');
