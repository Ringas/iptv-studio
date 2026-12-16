import assert from 'node:assert/strict';
import http from 'node:http';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';

const run = promisify(execFile);
const packet = Buffer.alloc(188 * 2, 0xff);
packet[0] = 0x47;
packet[188] = 0x47;
const segment = Buffer.concat(Array.from({length: 2400}, () => packet)); // ≈900 KB

function master(variants) {
  return '#EXTM3U\n' + variants.map(([bandwidth, resolution, path]) =>
    `#EXT-X-STREAM-INF:BANDWIDTH=${bandwidth},RESOLUTION=${resolution}\n${path}`).join('\n') + '\n';
}

function media(path) {
  return `#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\n${path}\n#EXTINF:6,\n${path}\n`;
}

const servers = [];
function serve(routes) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const url = new URL(req.url, 'http://x');
      const body = routes[url.pathname];
      if (body === undefined) {
        res.writeHead(404).end();
        return;
      }
      res.writeHead(200, {'Content-Type': Buffer.isBuffer(body) ? 'video/mp2t' : 'application/vnd.apple.mpegurl'});
      res.end(body);
    });
    server.listen(0, '127.0.0.1', () => {
      servers.push(server);
      resolve('http://127.0.0.1:' + server.address().port);
    });
  });
}

async function probe(url, minHeight) {
  const {stdout} = await run('node', ['probe.mjs', url], {env: {...process.env, IPTV_PROBE_MIN_HEIGHT: String(minHeight)}});
  return JSON.parse(stdout.trim().split('\n').at(-1));
}

try {
  // 1. A compliant 720p rendition must win over a 4K rendition.
  const base = await serve({
    '/master.m3u8': master([[8000000, '3840x2160', '2160.m3u8'], [1500000, '1280x720', '720.m3u8']]),
    '/720.m3u8': media('seg.ts'),
    '/2160.m3u8': media('seg.ts'),
    '/seg.ts': segment,
  });
  const picked = await probe(base + '/master.m3u8', 720);
  assert.equal(picked.status, '保留', JSON.stringify(picked));
  assert.equal(picked.resolution?.height, 720, JSON.stringify(picked));
  assert(picked.note.some(note => note.includes('按门槛选最低标称带宽')), JSON.stringify(picked.note));
  assert(!picked.note.some(note => note.includes('3840x2160')), JSON.stringify(picked.note));

  // 2. Renditions below the height floor are skipped instead of being sampled.
  const low = await serve({
    '/master.m3u8': master([[600000, '854x480', '480.m3u8'], [5000000, '1920x1080', '1080.m3u8']]),
    '/480.m3u8': media('seg.ts'),
    '/1080.m3u8': media('seg.ts'),
    '/seg.ts': segment,
  });
  const upgraded = await probe(low + '/master.m3u8', 720);
  assert.equal(upgraded.resolution?.height, 1080, JSON.stringify(upgraded));
  assert(upgraded.note.some(note => note.includes('5000000')), JSON.stringify(upgraded.note));

  // 3. When no rendition meets the floor, the route is still measured so the report
  //    can say "resolution too low" instead of "unreadable".
  const none = await serve({
    '/master.m3u8': master([[900000, '854x480', '480.m3u8'], [400000, '640x360', '360.m3u8']]),
    '/480.m3u8': media('seg.ts'),
    '/360.m3u8': media('seg.ts'),
    '/seg.ts': segment,
  });
  const measured = await probe(none + '/master.m3u8', 720);
  assert.equal(measured.status, '保留', JSON.stringify(measured));
  assert.equal(measured.resolution?.height, 360, JSON.stringify(measured));
} finally {
  for (const server of servers) server.close();
}

console.log('PASS: 多码率源按门槛选最低可用档位；低于门槛的档位直接跳过；无档达标时仍测最低档以便报出真实分辨率。');
