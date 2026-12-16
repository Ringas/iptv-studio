import assert from 'node:assert/strict';
import http from 'node:http';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {upstreamFailure} from './media-http.mjs';

const run = promisify(execFile);

// 1. Text notices: HTTP 200 with a human message, no numeric cooldown.
const notices = [
  ['849116810 节目播出调整，换个内容看看吧！（咪咕版权屏蔽：当前节目在咪咕没有版权，通常节目结束后自动恢复，可先切到其他源的同名频道）', 'rights_blocked'],
  ['644368714 开通钻石会员即可免费畅看哦~', 'paywall'],
  ['重庆频道 1 当前不在官网公开列表中', 'channel_offline'],
];
for (const [body, category] of notices) {
  const info = upstreamFailure(body, {}, 'entry', 200);
  assert(info, 'notice not recognised: ' + body);
  assert.equal(info.upstreamCategory, category, body);
  assert.equal(info.retryable, false, 'notice must not auto-retry: ' + body);
  assert.equal(info.upstreamCooldown, false, body);
}

// 2. Cooldown wording still wins over notice classification.
const cooldown = upstreamFailure('咪咕视频：短时间内连续请求了 6 个不同频道，疑似播放器批量探测，已暂停解析；停止探测约 5 秒后自动恢复', {}, 'entry', 200);
assert(cooldown.upstreamCooldown, 'cooldown wording must stay a cooldown');
assert.equal(cooldown.upstreamCategory, undefined);
assert(cooldown.retryAfter >= 5);

// 3. Real manifests and unrelated bodies must not be classified as notices.
for (const body of ['#EXTM3U\n#EXTINF:6,\na.ts', '{"ok":true}', '<html>nope</html>', '']) {
  const info = upstreamFailure(body, {}, 'entry', 200);
  assert.equal(info, null, 'unexpected classification: ' + body);
}

const servers = [];
function serve(payload, type) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      res.writeHead(200, {'Content-Type': type});
      res.end(payload);
    });
    server.listen(0, '127.0.0.1', () => {
      servers.push(server);
      resolve('http://127.0.0.1:' + server.address().port + '/live');
    });
  });
}

function tsPacket() {
  const buffer = Buffer.alloc(188 * 2, 0xff);
  buffer[0] = 0x47;
  buffer[188] = 0x47;
  return buffer;
}

try {
  // 4. probe.mjs must report the media format instead of "非 HLS".
  const tsUrl = await serve(tsPacket(), 'video/mp2t');
  const ts = JSON.parse((await run('node', ['probe.mjs', tsUrl])).stdout.trim().split('\n').at(-1));
  assert.equal(ts.status, 'HTTP-TS', JSON.stringify(ts));
  assert.equal(ts.format, 'ts');

  const flvUrl = await serve(Buffer.concat([Buffer.from('FLV\x01\x05\x00\x00\x00\x09'), Buffer.alloc(64)]), 'video/x-flv');
  const flv = JSON.parse((await run('node', ['probe.mjs', flvUrl])).stdout.trim().split('\n').at(-1));
  assert.equal(flv.status, 'HTTP-FLV', JSON.stringify(flv));

  // 5. A text notice must surface its category through the probe result.
  const noticeUrl = await serve(Buffer.from('644368714 开通钻石会员即可免费畅看哦~'), 'text/plain;charset=UTF-8');
  const notice = JSON.parse((await run('node', ['probe.mjs', noticeUrl])).stdout.trim().split('\n').at(-1));
  assert.equal(notice.upstreamCategory, 'paywall', JSON.stringify(notice));
  assert.equal(notice.status, '未能验证');
} finally {
  for (const server of servers) server.close();
}

console.log('PASS: 文案分类、冷却优先、TS/FLV 魔数与穿透结果均正确。');
