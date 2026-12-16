import {spawn} from 'node:child_process';
import {setTimeout as sleep} from 'node:timers/promises';
import {mediaFetch,responseFailure,upstreamFailureError} from './media-http.mjs';

const STREAM_FORMATS=['HTTP-TS','HTTP-FLV'];
const now=()=>performance.now()/1000;
const round=n=>Math.round(n*100)/100;
const unverified=message=>Object.assign(new Error(message),{unverified:true});
const key=s=>s.seq===null?JSON.stringify([s.url,s.span]):String(s.seq);
const timedOut=e=>[408,504].includes(e.httpStatus)||['TimeoutError','AbortError'].includes(e.name)||
  /ETIMEDOUT|UND_ERR_(?:CONNECT|HEADERS|BODY)_TIMEOUT|timeout|timed out/i.test([e.message,e.cause?.code].join(' '));

export function rateLimitError(response,stage,detail=''){
  const header=response.headers.get('retry-after')?.trim();
  const seconds=header && /^\d+$/.test(header)?Number(header):(Date.parse(header)-Date.now())/1000;
  const hint=detail.match(/(?:停止探测|等待|冷却)[^\d]{0,8}(\d+)\s*秒/);
  const retryAfter=Math.max(6,Math.ceil(seconds)||0,hint?Number(hint[1])+1:0);
  return Object.assign(new Error(stage+' '+new URL(response.url).hostname+' HTTP 429'+(detail?'，'+detail:'')),
    {status:'上游限流',httpStatus:429,retryAfter});
}

async function readMedia(seg,headers,sampleLimit){
  const h={...headers};
  if(seg.span)h.Range=`bytes=${seg.span.start}-${seg.span.end}`;
  const res=await mediaFetch(seg.url,{headers:h,signal:AbortSignal.timeout(10000)});
  const chunks=[];
  let bytes=0,sampled=0;
  try{
    if(!res.ok){
      const info=await responseFailure(res,'media');
      if(info)throw upstreamFailureError(info);
      throw Object.assign(new Error(`媒体节点 HTTP ${res.status}`),{httpStatus:res.status,stage:'media'});
    }
    if(seg.span && (res.status!==206||!res.headers.get('content-range')?.startsWith(`bytes ${seg.span.start}-${seg.span.end}/`)))
      throw unverified('服务器未返回指定媒体字节范围');
    if(/text\/html|json|mpegurl/i.test(res.headers.get('content-type')||'')){
      const info=await responseFailure(res,'media');
      if(info)throw upstreamFailureError(info);
      throw unverified('媒体地址返回清单或错误页面');
    }
    for await(const b of res.body){
      if(bytes+b.length>64*1024*1024)throw unverified('单片超出检测流量上限');
      if(sampled<sampleLimit){
        const part=Buffer.from(b.subarray(0,sampleLimit-sampled));
        chunks.push(part);sampled+=part.length;
      }
      bytes+=b.length;
    }
    if(!bytes || (seg.span&&bytes!==seg.span.end-seg.span.start+1))throw new Error('媒体分片不完整');
    return {bytes,sample:Buffer.concat(chunks)};
  }finally{if(!res.bodyUsed)await res.body?.cancel();}
}

export function decodeFrames(buffer,continuous=false){
  return new Promise((resolve,reject)=>{
    // Only the supplied bytes may be opened. No secondary URLs, devices or media files.
    const ff=spawn(process.env.FFMPEG_BIN||'ffmpeg',['-hide_banner','-loglevel','info','-nostdin','-protocol_whitelist','pipe',
      '-threads','1','-i','pipe:0','-map','0:v:0','-frames:v',continuous?'6':'1','-an','-vf','showinfo','-f','null','-'],
      {windowsHide:true,stdio:['pipe','ignore','pipe']});
    let pending='',size,stderrTail='';
    const frames=[];
    function parseLine(line){
      const match=line.match(/Parsed_showinfo[^\n]*\bn:\s*(\d+)[^\n]*\bpts_time:([^\s]+)[^\n]*\bs:(\d+)x(\d+)/);
      if(!match)return;
      const pts=Number(match[2]);
      size={width:+match[3],height:+match[4],source:'FFmpeg 实际解码帧'};
      if(frames.length<16)frames.push({pts,index:+match[1]});
    }
    const timeout=setTimeout(()=>ff.kill('SIGKILL'),4500);
    ff.on('error',()=>{clearTimeout(timeout);reject(unverified('无法运行 FFmpeg 首帧解码器'));});
    ff.stdin.on('error',()=>{});
    ff.stderr.on('data',data=>{
      stderrTail=(stderrTail+data.toString()).slice(-4000);
      pending+=data.toString();
      const lines=pending.split('\n');pending=lines.pop();
      for(const line of lines)parseLine(line);
      if(pending.length>16000)pending=pending.slice(-16000);
    });
    ff.on('close',code=>{
      clearTimeout(timeout);
      parseLine(pending);
      const timestamps=frames.map(frame=>frame.pts);
      const advancing=timestamps.length>=3&&timestamps.every((pts,i)=>Number.isFinite(pts)&&(i===0||pts>timestamps[i-1]));
      if(code===0&&size&&(!continuous||advancing)){
        resolve({resolution:size,frames:frames.length,pts:timestamps,pts_advanced:advancing});
      }else{
        const error=unverified(continuous?'精测未取得至少 3 帧及严格推进的有效时间戳':'在抽样媒体中未解出视频帧');
        error.decodeEvidence={state:'not_verified',exit_code:code,stderr_tail:stderrTail,frames:frames.length,pts:timestamps.map(p=>Number.isFinite(p)?p:null),pts_advanced:advancing};
        reject(error);
      }
    });
    ff.stdin.end(buffer);
  });
}

// Deeper media inspection: the first-frame decoder above only proves a video
// frame exists. Playable-but-broken streams need audio, freeze, black frame,
// decode-error, mosaic and A/V sync evidence too. Every check reads only the
// supplied buffer; no secondary URLs or devices are opened.
function runMediaProbe(buffer,args,timeoutMs=5000){
  return new Promise(resolve=>{
    const ff=spawn(process.env.FFMPEG_BIN||'ffmpeg',['-hide_banner','-loglevel','info','-nostdin',
      '-protocol_whitelist','pipe','-threads','1','-i','pipe:0',...args,'-f','null','-'],
      {windowsHide:true,stdio:['pipe','ignore','pipe']});
    let stderr='';
    const timer=setTimeout(()=>ff.kill('SIGKILL'),timeoutMs);
    ff.stdin.on('error',()=>{});
    // Keep the head: showinfo/ashowinfo first-frame PTS must survive even when
    // a long sample emits more than the tail window of decoder chatter.
    ff.stderr.on('data',data=>{stderr=(stderr+data.toString()).slice(-262144);});
    ff.on('error',()=>{clearTimeout(timer);resolve({code:-1,stderr});});
    ff.on('close',code=>{clearTimeout(timer);resolve({code,stderr});});
    ff.stdin.end(buffer);
  });
}
function sumDurations(stderr,name){
  let total=0,events=0;
  for(const line of stderr.split('\n')){
    const match=line.match(new RegExp(`${name}_duration:\\s*([\\d.]+)`));
    if(match){total+=Number(match[1])||0;events++;}
  }
  return {seconds:Math.round(total*100)/100,events};
}
// Per-segment review samples for full-window media-quality recheck.
const REVIEW_LIMIT=512*1024,REVIEW_TOTAL=24*1024*1024;
// A truncated TS sample cut at an arbitrary byte causes conceal errors when
// concatenated with the next segment. Trim it at the last complete video PES
// boundary (188-byte TS packets) so joins do not look like mosaic.
function trimTsAtPes(sample,limit=REVIEW_LIMIT){
  if(!sample||sample.length<188||sample[0]!==0x47)return null;
  const end=Math.min(sample.length,limit);
  let boundary=-1;
  for(let o=0;o+188<=end;o+=188){
    // Corrupt packets can lose sync bytes; keep scanning rather than dropping
    // the whole sample (that corrupt segment is exactly what review must see).
    if(sample[o]!==0x47)continue;
    if(!(sample[o+1]&0x40))continue;
    const afc=(sample[o+3]>>4)&3;
    let p=o+4;
    if(afc&2){if(p>=sample.length)continue;p+=1+sample[p];}
    if(!(afc&1))continue;
    if(p+4<=sample.length&&sample[p]===0&&sample[p+1]===0&&sample[p+2]===1){
      const sid=sample[p+3];
      if(sid>=0xe0&&sid<=0xef)boundary=o;
    }
  }
  if(boundary>0)return sample.subarray(0,boundary);
  // No usable PES boundary: fall back to whole TS packets so corrupted data is
  // still reviewed instead of silently skipped.
  return sample.subarray(0,Math.floor(end/188)*188);
}
// fMP4 segments (EXT-X-MAP) are fragmented MP4: top-level boxes such as
// styp/sidx/moof/mdat. Cutting one at an arbitrary byte makes the demuxer fail
// on a structurally invalid box, so keep only complete boxes and never split a
// moof from its mdat. A single fragment larger than the 512KB budget is kept
// whole (iff within this cap) so the review sample stays decodable.
const FMP4_SAMPLE_CAP=4*1024*1024;
function fmp4Boxes(sample){
  const boxes=[];
  let o=0;
  while(o+8<=sample.length){
    let size=sample.readUInt32BE(o);
    const type=sample.toString('latin1',o+4,o+8);
    if(size===1){
      if(o+16>sample.length)break;
      size=Number(sample.readBigUInt64BE(o+8));
    }else if(size===0)size=sample.length-o;
    if(size<8||o+size>sample.length)break;
    boxes.push({type,offset:o,end:o+size});
    o+=size;
  }
  return {boxes,complete:o===sample.length};
}
function trimFmp4AtBoxes(sample,limit=REVIEW_LIMIT){
  if(!sample||sample.length<8)return null;
  const {boxes}=fmp4Boxes(sample);
  let best=null,firstMediaEnd=null;
  for(const box of boxes){
    if(box.type!=='mdat')continue;
    if(firstMediaEnd===null)firstMediaEnd=box.end;
    if(box.end<=limit)best=box.end;
    else break;
  }
  if(best===null&&firstMediaEnd!==null&&firstMediaEnd<=FMP4_SAMPLE_CAP)best=firstMediaEnd;
  return best===null?null:sample.subarray(0,best);
}
// Decode video and audio in ONE pass so their PTS share a common time base.
// Two independent decoders produced incomparable first-frame timestamps, which
// made an A/V-sync verdict unreliable; a single filtergraph fixes that.
// If the sample has no audio track the graph fails to bind; retry video-only.
const FILTERS={
  withAudio:'[0:v:0]split=2[v1][v2];[v1]showinfo[vo];[v2]blackdetect=d=2:pix_th=0.02:picture_black_ratio_th=0.98[vb];[0:a:0]asplit=2[a1][a2];[a1]ashowinfo[ao];[a2]silencedetect=n=-50dB:d=2[ab]',
  videoOnly:'[0:v:0]split=2[v1][v2];[v1]showinfo[vo];[v2]blackdetect=d=2:pix_th=0.02:picture_black_ratio_th=0.98[vb]'};
const MAPS={withAudio:['[vo]','[vb]','[ao]','[ab]'],videoOnly:['[vo]','[vb]']};
const NO_AUDIO=/Stream specifier ':a:0'|matches no streams|does not contain any stream/i;
function avProbe(buffer,timeout,kind){
  const args=['-filter_complex',FILTERS[kind]];
  for(const map of MAPS[kind])args.push('-map',map);
  return runMediaProbe(buffer,args,timeout);
}
export async function inspectMedia(buffer,continuous=false,options={}){
  const timeout=options.timeout??(continuous?11000:7000);
  let probe=await avProbe(buffer,timeout,'withAudio');
  // Only a missing audio *stream* triggers the video-only retry. A failing
  // audio decode with a present track must stay a real no_audio/bad-audio issue.
  const noStream=NO_AUDIO.test(probe.stderr);
  if(noStream)probe=await avProbe(buffer,timeout,'videoOnly');
  const frames=[],timestamps=[],checksums=[],audioPts=[],frameDurations=[];let size=null;
  for(const line of probe.stderr.split('\n')){
    const match=line.match(/Parsed_showinfo[^\n]*\bn:\s*(\d+)[^\n]*\bpts_time:([^\s]+)[^\n]*\bs:(\d+)x(\d+)/);
    if(match){
      const pts=Number(match[2]);
      size={width:+match[3],height:+match[4],source:'FFmpeg 实际解码帧'};
      if(frames.length<16){frames.push({pts,index:+match[1]});timestamps.push(pts);}
      const digest=line.match(/\bchecksum:([0-9A-Fa-f]+)/);
      if(digest)checksums.push({pts,value:digest[1]});
      const duration=line.match(/\bduration_time:([\d.]+)/);
      if(duration){const value=Number(duration[1]);if(Number.isFinite(value)&&value>0&&frameDurations.length<4096)frameDurations.push(value);}
      continue;
    }
    const a=line.match(/Parsed_ashowinfo[^\n]*\bpts_time:([^\s]+)/);
    if(a)audioPts.push(Number(a[1]));
  }
  const advancing=timestamps.length>=3&&timestamps.every((pts,i)=>Number.isFinite(pts)&&(i===0||pts>timestamps[i-1]));
  const decoded=probe.code===0&&size&&(!continuous||advancing);
  // Median per-frame duration gives an fps estimate even when a review buffer
  // joins several segments (page PTS may reset across joins).
  let fps=null;
  if(frameDurations.length>=3){
    const sorted=frameDurations.slice().sort((a,b)=>a-b);
    const median=sorted[sorted.length>>1];
    if(median>0)fps=Math.round(100/median)/100;
  }
  // Identical frame checksums over >=1.2s of media time is a frozen picture.
  let longest=0,runStart=null,runEnd=null,lastValue=null,lastPts=null;
  for(const item of checksums){
    if(item.value===lastValue&&Number.isFinite(item.pts)&&Number.isFinite(lastPts)){
      runEnd=item.pts;
    }else{runStart=item.pts;runEnd=item.pts;lastValue=item.value;}
    if(Number.isFinite(runStart)&&Number.isFinite(runEnd))longest=Math.max(longest,runEnd-runStart);
    lastPts=item.pts;
  }
  const freeze={seconds:Math.round(longest*100)/100,events:longest>=1.2?1:0,open:longest>=1.2};
  const black=sumDurations(probe.stderr,'black');
  // Mosaic / block corruption: concealed macroblocks or decode-level errors.
  // Joining trimmed review samples can emit demuxer "Packet corrupt" at each
  // join from continuity-counter resets; that is not picture corruption.
  const conceal=(probe.stderr.match(/concealing\s+\d+\s+(?:DC|AC|MV)/gi)||[]).length;
  const blockErrors=(probe.stderr.match(/error while decoding MB|mb_type .* too large|sub_mb_type .* out of range/gi)||[]).length;
  const packetCorrupt=(probe.stderr.match(/Packet corrupt/gi)||[]).length;
  const decodedCorrupt=/corrupt decoded frame/i.test(probe.stderr);
  const corruption=conceal>0||blockErrors>0||decodedCorrupt||(!options.review&&packetCorrupt>0);
  const silence=sumDurations(probe.stderr,'silence');
  const audioOk=!noStream&&probe.code===0&&audioPts.length>=2;
  const firstVideo=timestamps.find(Number.isFinite),firstAudio=audioPts.find(Number.isFinite);
  const sync=Number.isFinite(firstVideo)&&Number.isFinite(firstAudio)?Math.round(Math.abs(firstVideo-firstAudio)*100)/100:null;
  const audioSpan=audioPts.length>1?Math.max(...audioPts)-Math.min(...audioPts):0;
  const issues=[];
  if(!decoded)issues.push('decode_failed');
  if(freeze.open)issues.push('frozen');
  // pix_th=0.02 keeps genuine black (Y=16) detectable while dark scenes (Y>=31)
  // no longer trigger; require 2s so a momentary fade cannot retire a route.
  if(black.seconds>=2)issues.push('black');
  if(corruption)issues.push('corruption');
  if(!audioOk)issues.push('no_audio');
  else if(silence.seconds>=Math.max(2,audioSpan*0.8))issues.push('silent');
  // A/V offset is now measured in a single decoder pass. Flag only clear
  // desync (>=1.5s): normal/encoder priming stays at ~0.02s, real desync ~2s.
  if(audioOk&&sync!==null&&sync>=1.5)issues.push('av_desync');
  // Slideshow-like streams (1-5fps) still change every frame, so freeze cannot
  // catch them; use the decoded frame interval with a configurable floor.
  const minFps=Number(process.env.IPTV_PROBE_MIN_FPS)||10;
  if(fps!==null&&fps<minFps)issues.push('low_fps');

  return {resolution:size,frames:frames.length,pts:timestamps,pts_advanced:advancing,
    audio:{present:audioOk,frames:audioPts.length,pts:audioPts.slice(0,16),silence_seconds:silence.seconds},
    freeze,black,corruption,conceal,blockErrors,packetCorrupt,fps,av_sync_seconds:sync,media_issues:issues,
    evidence_state:decoded&&audioOk?'passed':'not_verified'};
}

// One continuous empty-buffer interval is one estimated stall, including tail
// samples. Integer microseconds avoid inventing events at the 0.1s boundary.
export class PlaybackBuffer {
  constructor(){this.last=null;this.available=0;this.missing=0;this.open=0;this.count=0;}
  micros(value){
    if(!Number.isFinite(value)||value<0)throw new RangeError('无效缓冲时间');
    return Math.round(value*1e6);
  }
  advance(at){
    const t=this.micros(at);
    if(this.last===null)return 0;
    if(t<this.last)throw new RangeError('缓冲时钟不能倒退');
    const elapsed=t-this.last,missing=Math.max(0,elapsed-this.available);
    this.available=Math.max(0,this.available-elapsed);this.last=t;
    if(missing){
      const prior=this.open;this.open+=missing;this.missing+=missing;
      if(prior<=100000&&this.open>100000)this.count++;
    }
    return missing/1e6;
  }
  append(duration,at){
    const amount=this.micros(duration);
    if(!amount)throw new RangeError('无效分片时长');
    const added=this.advance(at),closed=this.open/1e6;
    if(this.last===null)this.last=this.micros(at);
    this.available+=amount;this.open=0;
    return {added_stall_seconds:added,closed_gap_seconds:closed};
  }
  snapshot(){
    return {available_seconds:this.available/1e6,stall_seconds:this.missing/1e6,
      stalls:this.count,open_gap_seconds:this.open/1e6,is_starving:this.open>0};
  }
}

function probePolicy(){
  return {criteria:'both',min_speed:100,min_height:720,realtime_margin:1.2,...JSON.parse(process.env.IPTV_PROBE_POLICY||'{}')};
}
// An HLS sample is downloaded ahead of playback, so bytes/second only measures the
// server's burst rate. Media seconds per download second is what playback actually
// experiences: below 1 the buffer drains and the route cannot hold realtime.
export function marginOf(mediaSeconds,download){
  if(!Number.isFinite(mediaSeconds)||!Number.isFinite(download)||download<=0)return null;
  return mediaSeconds/download;
}
// Prefer the margin whenever it was measured, and keep the absolute bitrate floor for
// live transports (UDP/RTP/RTSP/RTMP) where the sample already runs at source rate.
export function bandwidthOk(policy,margin,speed){
  if(policy.criteria==='resolution')return true;
  const floor=Number(policy.realtime_margin);
  if(Number.isFinite(margin)&&Number.isFinite(floor)&&floor>0)return margin>=floor;
  return Number.isFinite(speed)&&speed>policy.min_speed;
}
export function recoveryDecision(r){
  const policy=r.policy||probePolicy();
  const reasons=[];
  if(!r.pipeline)reasons.push('not_pipeline');
  if(!r.managed)reasons.push('not_managed');
  if(r.rechecking)reasons.push('entry_recheck');
  if(r.stalls!==1)reasons.push('stall_count_not_one');
  if(!Number.isFinite(r.stall_seconds)||r.stall_seconds<=0||r.stall_seconds>1)reasons.push('stall_duration_outside_limit');
  if(r.gaps!==0)reasons.push('media_gaps');
  if(r.retries!==0)reasons.push('media_retries');
  if(!r.advanced)reasons.push('live_not_verified');
  if(!r.decoded||!Number.isFinite(r.decoded_frames)||r.decoded_frames<3)reasons.push('decode_not_verified');
  if(policy.criteria!=='speed'&&(!Number.isFinite(r.height)||r.height<policy.min_height))reasons.push('height_below_threshold');
  if(!bandwidthOk(policy,r.realtime_margin,r.speed))reasons.push('realtime_margin_below_threshold');
  if(r.buffer_unsettled)reasons.push('buffer_gap_not_closed');
  return {eligible:reasons.length===0,reasons};
}

// Compare scheduled instants, not a freshly sampled elapsed+remaining sum.
// Match the buffer clock precision; the actual wait still reaches the deadline.
export function playlistRefreshDecision(reloadAt,deadline,at){
  if(![reloadAt,deadline,at].every(Number.isFinite))throw unverified('无效刷新截止时间');
  return at>=deadline||Math.round(reloadAt*1e6)>=Math.round(deadline*1e6)?'finish':'reload';
}
export async function waitUntil(deadline){
  while(now()<deadline)await sleep(Math.max(1,Math.ceil((deadline-now())*1000)));
}

async function observe(list,quick,headers,manifest,timing,progress){
  const evidence=timing.evidence;
  if(list.ended)throw unverified('清单已结束，无法验证实时直播');
  if(!list.segments.length)throw unverified('未找到完整媒体分片');
  const initial=new Set(list.segments.map(key)),seen=new Set();
  let first=list.segments.length-1,behind=0;
  while(first>0 && behind<3*list.target){behind+=list.segments[first].duration;first--;}
  if(quick||timing.pipeline)first=Math.max(0,list.segments.length-2);
  let pending=list.segments.slice(first),last=null,newMedia=false,stall=0,stalls=0;
  const playbackBuffer=new PlaybackBuffer(),bufferTrace=[];
  let lastDecision=null;
  let consecutiveMissing=0,verifiedNew=false;
  let decodeSamples=[],decodeBytes=0;
  // Review samples are grouped by init segment: TS needs none, while fMP4
  // needs its EXT-X-MAP init once before the fragments. A map change starts a
  // new group so each concatenated sample stays a valid decodable stream.
  let reviewGroups=new Map(),reviewBytes=0,reviewState=null;
  const initCache=new Map();
  async function loadInit(map){
    const cacheKey=map.url+(map.range?'@'+map.range:'');
    if(initCache.has(cacheKey))return initCache.get(cacheKey);
    let span=null;
    if(map.range){
      const m=map.range.match(/^(\d+)@(\d+)$/);
      if(!m)throw unverified('初始化分片字节范围不完整');
      span={start:+m[2],end:+m[2]+(+m[1])-1};
    }
    const data=await readMedia({url:map.url,span},headers,2*1024*1024);
    if(data.bytes!==data.sample.length)throw unverified('初始化分片超出解码样本上限');
    initCache.set(cacheKey,data.sample);
    return data.sample;
  }
  function reviewGroup(groupKey,init){
    let group=reviewGroups.get(groupKey);
    if(!group){
      group={key:groupKey,init:init||null,samples:[],bytes:0};
      if(group.init){group.bytes+=group.init.length;reviewBytes+=group.init.length;}
      reviewGroups.set(groupKey,group);
    }
    return group;
  }
  let resolution=null,mediaIssues=[],mediaQuality=null;
  let firstReady=0,bytes=0,download=0,retries=0,gaps=0,segments=0,mediaSeconds=0,lastNew=now(),mediaStart=now();
  const window=Math.min(55,Math.max(24,3*list.target)),baseLimit=quick?Math.min(24,Math.max(6,2*list.target)):window;
  let limit=baseLimit,recovery=null;
  function startRecovery(){
    const state=playbackBuffer.snapshot();
    const context={policy:probePolicy(),pipeline:Boolean(timing.pipeline)&&!quick,managed:process.env.IPTV_PROBE_MANAGED==='1',
      rechecking:process.env.IPTV_PROBE_RECHECK==='1',stalls,stall_seconds:stall,gaps,retries,
      advanced:newMedia&&verifiedNew,decoded:evidence.decode?.state==='passed'&&evidence.decode?.pts_advanced,
      decoded_frames:evidence.decode?.frames,height:resolution?.height,speed:download?bytes/(download*1000):0,
      realtime_margin:marginOf(mediaSeconds,download),
      buffer_unsettled:state.is_starving||state.available_seconds<=0};
    lastDecision={...recoveryDecision(context),context};
    if(recovery){lastDecision.eligible=false;lastDecision.reasons.push('recovery_already_attempted');}
    if(!lastDecision.eligible)return false;
    recovery={state:'observing',trigger:lastDecision,started:now(),initialKeys:new Set(list.segments.map(key)),decoded:null,
      initial:{seconds:round(now()-mediaStart),bytes,download,media_seconds:round(mediaSeconds),segments,stalls,stall_seconds:round(stall),gaps,retries}};
    limit=now()-mediaStart+window;
    progress('短暂不稳 · 同会话完整复核，不重开入口');
    return true;
  }
  function checkRecovery(){
    if(recovery?.state==='observing'&&(stalls>recovery.initial.stalls||gaps>recovery.initial.gaps||retries>recovery.initial.retries)){
      recovery.state='failed';recovery.reason='继续观察仍有异常，保留原冷却入口复测';limit=baseLimit;
    }
  }
  function recoveryEvidence(){
    return recovery?{state:recovery.state,kind:'same_session',required_seconds:window,seconds:round(now()-recovery.started),
      initial_observation:recovery.initial,trigger:recovery.trigger,decode:recovery.decoded,reason:recovery.reason}:null;
  }
  function syncBuffer(at,duration){
    const change=duration===undefined?{added_stall_seconds:playbackBuffer.advance(at)}:playbackBuffer.append(duration,at);
    const state=playbackBuffer.snapshot();stall=state.stall_seconds;stalls=state.stalls;
    return {...state,...change};
  }
  function traceBuffer(phase,detail={}){
    bufferTrace.push({phase,at:round(now()-mediaStart),...playbackBuffer.snapshot(),...detail});
    if(bufferTrace.length>64)bufferTrace.shift();
  }
  function diagnostics(){
    return {buffer_estimate:{model:'declared_duration_at_probe_ready',threshold_seconds:0.1,
      ...playbackBuffer.snapshot(),trace:bufferTrace.slice()},recovery_check:lastDecision,
      ...(recovery?{recovery:recoveryEvidence()}:{} )};
  }
  timing.observeFailure=error=>{
    syncBuffer(now());traceBuffer('probe_error',{error:error.name,httpStatus:error.httpStatus});
    if(recovery?.state==='observing'){recovery.state='interrupted';recovery.reason=error.message;}
    lastDecision={...lastDecision,eligible:false,reasons:[...(lastDecision?.reasons||[]),'probe_incomplete']};
    return diagnostics();
  };
  const notes=[];
  let handoff=null,decodeCalls=0;
  // RFC 8216 section 6.3.4: changed playlists wait a target duration;
  // unchanged playlists wait half. Downloads/decoding already consume that wait.
  let reloadAt=mediaStart+list.target;
  // Full-window media review: one extra decode over the per-segment 512KB
  // samples collected across the whole observation window. Without this the
  // decoder only inspected the opening segment(s), so mid-window mosaic,
  // black, freeze or silence could pass unnoticed.
  async function reviewWindow(){
    if(reviewState)return reviewState;
    const groups=[...reviewGroups.values()].filter(g=>g.samples.length);
    if(!groups.length)return reviewState={decoded:null,issues:[]};
    const issues=[],decodedGroups=[];
    let segments=0,fps=null,conceal=0,blockErrors=0,packetCorrupt=0;
    let freeze={seconds:0,events:0,open:false},black={seconds:0,events:0},silence=0,sync=null;
    for(const group of groups){
      const decoded=await inspectMedia(Buffer.concat([...(group.init?[group.init]:[]),...group.samples]),false,{review:true,timeout:12000});
      decodedGroups.push(decoded);
      for(const issue of decoded.media_issues||[])if(!issues.includes(issue))issues.push(issue);
      segments+=group.samples.length;
      if(fps===null&&Number.isFinite(decoded.fps))fps=decoded.fps;
      conceal+=decoded.conceal||0;blockErrors+=decoded.blockErrors||0;packetCorrupt+=decoded.packetCorrupt||0;
      if((decoded.freeze?.seconds||0)>freeze.seconds)freeze=decoded.freeze;
      if((decoded.black?.seconds||0)>black.seconds)black=decoded.black;
      silence=Math.max(silence,decoded.audio?.silence_seconds||0);
      if(Number.isFinite(decoded.av_sync_seconds)&&(sync===null||decoded.av_sync_seconds>sync))sync=decoded.av_sync_seconds;
    }
    for(const issue of issues)if(!mediaIssues.includes(issue))mediaIssues.push(issue);
    mediaQuality=mediaQuality||{};
    mediaQuality.window_review={segments,bytes:reviewBytes,groups:groups.length,
      init_included:groups.some(g=>Boolean(g.init)),fps,issues,conceal,blockErrors,packetCorrupt,
      freeze,black,silence_seconds:silence,av_sync_seconds:sync};
    return reviewState={decoded:decodedGroups[0],issues};
  }
  async function result(quality){
    await reviewWindow();
    const margin=marginOf(mediaSeconds,download);
    if(mediaIssues.length)quality='媒体异常';
    return {quality,seconds:round(now()-mediaStart),segments,bytes,speed:download?round(bytes/(download*1000)):null,
      media_seconds:round(mediaSeconds),download_seconds:round(download),realtime_margin:margin===null?null:Math.round(margin*100)/100,
      media_bitrate:mediaSeconds>0?Math.round(bytes/mediaSeconds/1000):null,
      media_issues:mediaIssues,media_quality:mediaQuality,
      resolution,play_seconds:firstReady?round(now()-firstReady):0,stalls,stall_seconds:round(stall),advanced:newMedia,retries,gaps,note:notes,...diagnostics(),...(timing.pipeline?{handoff:{...handoff,observation_seconds:round(now()-mediaStart),decode_calls:decodeCalls,session_reused:Boolean(handoff)}}:{})};
  }
  for(;;){
  while(now()<mediaStart+limit){
    checkRecovery();if(now()>=mediaStart+limit)break;
    if(!pending.length){
      if(quick&&segments>=2&&verifiedNew)break;
      const deadline=mediaStart+limit,action=playlistRefreshDecision(reloadAt,deadline,now());
      traceBuffer('refresh_boundary',{action,scheduled_at_seconds:reloadAt-mediaStart,deadline_seconds:limit,
        requested_wait_seconds:Math.max(0,Math.min(reloadAt,deadline)-now())});
      if(action==='finish'){
        // Observe the whole window, but do not start a deadline refresh whose
        // response could not be consumed by the media loop.
        await waitUntil(deadline);
        traceBuffer('window_deadline',{deadline_seconds:limit});
        break;
      }
      await waitUntil(reloadAt);
      // Recheck after waking: timers can wake early or the event loop can run late.
      if(now()>=deadline){traceBuffer('refresh_skipped_after_wake',{deadline_seconds:limit});break;}
      const priorKeys=list.segments.map(key).join('\n'),reloadStarted=now();
      if(reloadStarted>=deadline){traceBuffer('refresh_skipped_before_request',{deadline_seconds:limit});break;}
      list=await manifest(list.url);
      const unchanged=list.segments.map(key).join('\n')===priorKeys;
      reloadAt=reloadStarted+Math.max(.5,list.target*(unchanged ? .5 : 1));
      if(list.ended)throw unverified('直播清单已结束');
      const pos=list.segments.findIndex(s=>key(s)===last);
      pending=(pos>=0?list.segments.slice(pos+1):list.segments).filter(s=>!seen.has(key(s)));
      if(pos<0 && last!==null && list.segments.length && list.segments[0].seq!==null && list.segments[0].seq>Number(last)+1)gaps++;
      if(!pending.length&&now()-lastNew>=Math.max(12,3*list.target))throw new Error('清单持续停更，未等到后续分片');
      continue;
    }
    const seg=pending.shift();
    last=key(seg);if(seen.has(last))continue;
    seen.add(last);
    if(seg.gap){gaps++;continue;}
    if(!Number.isFinite(seg.duration)||seg.duration<=0)throw unverified('清单未提供有效分片时长');
    if(seg.encryption!=='NONE')throw unverified('加密线路，当前探测器不能验证解码');
    const recoveryFrame=recovery?.state==='observing'&&!recovery.decoded&&!recovery.initialKeys.has(last);
    const fresh=!initial.has(last),verifyFrame=!resolution||(fresh&&!verifiedNew)||recoveryFrame;
    let init=Buffer.alloc(0);
    if(verifyFrame && seg.map)init=await loadInit(seg.map);
    // fMP4 review needs up to the full first fragment to trim at box boundaries.
    const sampleLimit=verifyFrame||seg.map?4*1024*1024:REVIEW_LIMIT;
    const t=now();
    let data;
    try{data=await readMedia(seg,headers,sampleLimit);}
    catch(e){
      if(e.unverified||STREAM_FORMATS.includes(e.status)||[401,403,429,607].includes(e.httpStatus))throw e;
      if(/HTTP (404|410)/.test(e.message)){
        gaps++;
        if(++consecutiveMissing>=2)throw e;
        notes.push('跳过已撤下的分片并继续检测');continue;
      }
      // The service already owns a cooled entry retry. Do not stack another full
      // timeout against the same stale segment before giving that retry a turn.
      if(process.env.IPTV_PROBE_MANAGED==='1'&&timedOut(e)){
        e.retryable=true;e.retryDeferred='entry_cooldown';e.stage??='media';
        notes.push('媒体请求已超时，不立即重复同一分片；交由入口冷却复测');
        throw e;
      }
      retries++;await sleep(1500);
      data=await readMedia(seg,headers,sampleLimit);
    }
    evidence.media={state:'passed',bytes:(evidence.media?.bytes||0)+data.bytes};
    const mediaReady=now();
    consecutiveMissing=0;bytes+=data.bytes;download+=mediaReady-t;
    // Keep a bounded sample of every segment for the end-of-window review:
    // TS is trimmed at video PES boundaries; fMP4 (EXT-X-MAP) is trimmed at
    // complete moof+mdat box boundaries with its init kept once per map.
    if(reviewBytes<REVIEW_TOTAL&&data.sample.length){
      let part=null,groupKey='',groupInit=null;
      if(data.sample[0]===0x47){
        part=data.bytes<=REVIEW_LIMIT?data.sample:trimTsAtPes(data.sample,REVIEW_LIMIT);
      }else if(seg.map){
        try{
          const candidate=trimFmp4AtBoxes(data.sample,REVIEW_LIMIT);
          if(candidate&&candidate.length){
            const mapKey=seg.map.url+(seg.map.range?'@'+seg.map.range:'');
            const existing=reviewGroups.get(mapKey);
            const init=existing?null:await loadInit(seg.map);
            const addition=candidate.length+(init?init.length:0);
            if(reviewBytes+addition<=REVIEW_TOTAL){
              groupKey=mapKey;groupInit=init;part=candidate;
            }
          }
        }catch{/* init unavailable: skip the review sample, decode path owns the error */}
      }
      if(part&&part.length){
        const group=reviewGroup(groupKey,groupInit);
        group.samples.push(part);group.bytes+=part.length;reviewBytes+=part.length;
      }
    }
    if(verifyFrame){
      decodeSamples.push(data.sample);decodeBytes+=data.sample.length;
      try{
        decodeCalls++;
        const decoded=await inspectMedia(Buffer.concat([init,...decodeSamples]),!quick);
        resolution=decoded.resolution;
        mediaIssues=decoded.media_issues;
        mediaQuality={audio:decoded.audio,freeze:decoded.freeze,black:decoded.black,
          corruption:decoded.corruption,conceal:decoded.conceal,blockErrors:decoded.blockErrors,
          packetCorrupt:decoded.packetCorrupt,fps:decoded.fps,av_sync_seconds:decoded.av_sync_seconds};
        if(!decoded.resolution||(!quick&&!decoded.pts_advanced)){
          const error=unverified(!quick?'精测未取得至少 3 帧及严格推进的有效时间戳':'在抽样媒体中未解出视频帧');
          error.decodeEvidence={state:'not_verified',...decoded};
          throw error;
        }
        evidence.decode={state:decoded.evidence_state,...decoded};
        if(recoveryFrame)recovery.decoded=decoded;
        decodeSamples=[];decodeBytes=0;
      }catch(error){
        if(error.decodeEvidence)evidence.decode=error.decodeEvidence;
        if(!error.unverified||decodeSamples.length>=3||decodeBytes>=8*1024*1024)throw error;
        notes.push('当前分片尚未解出画面，拼接后续分片继续验证');
        continue;
      }
      if((quick||timing.pipeline)&&Number(process.env.IPTV_PROBE_MIN_HEIGHT)>resolution.height){
        return {...await result('初检可播'),coarse_low:true};
      }
      if(timing.pipeline&&!handoff){
        handoff={coarse_seconds:round(now()-mediaStart),reused_bytes:bytes,reused_decoded_frames:evidence.decode.frames,initial_sequence:list.segments[0]?.seq};
        progress('精测 · 沿用粗筛媒体、解码和清单进度');
      }
      if(!segments){
        firstReady=now();
        timing.startup??=round(firstReady-timing.started);
      }
      if(fresh)verifiedNew=true;
    }
    const ready=now();
    const bufferChange=syncBuffer(ready,seg.duration);segments++;mediaSeconds+=Number(seg.duration)||0;
    traceBuffer('segment_ready',{segment:seg.seq??segments,duration:seg.duration,
      decode_checked:verifyFrame,media_seconds:round(mediaReady-t),validation_seconds:round(ready-mediaReady),...bufferChange});
    if(!initial.has(last)){newMedia=true;lastNew=ready;}
    checkRecovery();startRecovery();
    progress(`${segments} 片 · ${stalls} 次预计卡顿`);
    if(quick&&segments>=2&&verifiedNew)break;
  }
  if(segments<2)throw unverified('仅取得一个可解码分片，连续性尚未验证');
  if(quick){
    if(!verifiedNew)throw unverified('快检观察期内未取得新的可解码分片，建议连续复测');
    return await result(gaps||retries||stalls?'可播但不稳':'初检可播');
  }
  if(!newMedia&&limit<3*list.target)throw unverified('分片周期较长，观察窗口内无法确认直播推进');
  if(!newMedia)throw new Error('观察期内直播清单没有新增可读分片');
  syncBuffer(now());traceBuffer('window_end');
  checkRecovery();
  if(startRecovery())continue;
  if(recovery?.state==='observing'){
    const cleanBytes=bytes-recovery.initial.bytes,cleanDownload=download-recovery.initial.download;
    const cleanMedia=mediaSeconds-(recovery.initial.media_seconds||0);
    const margin=marginOf(cleanMedia,cleanDownload);
    const speed=cleanDownload?round(cleanBytes/(cleanDownload*1000)):null;
    if(now()>=recovery.started+window&&recovery.decoded?.pts_advanced&&segments-recovery.initial.segments>=2&&bandwidthOk(probePolicy(),margin,speed)&&(probePolicy().criteria==='speed'||resolution?.height>=probePolicy().min_height)){
      recovery.state='passed';
      notes.push('初始观察有短暂缓冲不足，已在同一会话完成完整无异常窗口、多帧解码和新增分片复核');
      return {...await result('流畅'),bytes:cleanBytes,speed,media_seconds:round(cleanMedia),download_seconds:round(cleanDownload),
        realtime_margin:margin===null?null:Math.round(margin*100)/100,
        media_bitrate:cleanMedia>0?Math.round(cleanBytes/cleanMedia/1000):null,segments:segments-recovery.initial.segments,
        stalls:stalls-recovery.initial.stalls,stall_seconds:round(stall-recovery.initial.stall_seconds),
        retries:retries-recovery.initial.retries,gaps:gaps-recovery.initial.gaps,advanced:true};
    }
    recovery.state='failed';recovery.reason='完整窗口未取得全部达标证据，保留原冷却入口复测';
  }
  return await result(stalls||gaps||retries>=2?'可播但不稳':'流畅');
  }
}

export async function playbackProbe(url,quick,headers,manifest,timing){
  timing.evidence={entry:{state:'not_verified'},manifest:{state:'not_verified'},media:{state:'not_verified'},decode:{state:'not_verified'},live:{state:'not_verified'}};
  const started=timing.started,mode=quick?'quick':'continuous',notes=[];
  let phase='正在打开清单',attempts=0;
  const tick=setInterval(()=>console.log(JSON.stringify({sample:true,phase,seconds:Math.floor(now()-started)})),1000);
  async function visit(address,depth){
    delete timing.observeFailure;
    if(depth>4)throw unverified('清单嵌套过深');
    const list=await manifest(address);
    timing.evidence.entry={state:'passed'};timing.evidence.manifest={state:'passed'};
    if(!list.variants.length){
      if(++attempts>3)throw unverified('已达到档位尝试上限');
      return observe(list,quick,headers,manifest,timing,msg=>{phase=msg;});
    }
    const minHeight=Number(process.env.IPTV_PROBE_MIN_HEIGHT)||0;
    const possible=v=>!v.resolution?.height||v.resolution.height>=minHeight;
    const sorted=list.variants.sort((a,b)=>b.rate-a.rate);
    const variants=(quick||timing.pipeline)&&minHeight?sorted.filter(possible):sorted.length<=3?sorted:[sorted[0],sorted[Math.floor(sorted.length/2)],sorted.at(-1)];
    // When declarations advertise only low variants, decode the best one before rejecting.
    if(!variants.length)variants.push(sorted[0]);
    let error,degraded,low,unresolved=false;
    for(const v of variants){
      if(attempts>=3){unresolved=true;break;}
      error=null;
      try{
        const r=await visit(v.url,depth+1);
        r.bitrate??=v.rate;
        if(v!==variants[0])r.fallback=true;
        if(r.coarse_low){low??=r;unresolved ||= Boolean(r.candidate_possible);continue;}
        if(r.quality!=='可播但不稳')return r;
        degraded??=r;
      }catch(e){if([429,607].includes(e.httpStatus))throw e;error=e;unresolved=true;}
      notes.push(`档位 ${v.rate} bps · ${error?.message||'连续性不足'}`);
      if(v!==variants.at(-1))await sleep(1500);
    }
    if(degraded)return degraded;
    if(low)return {...low,candidate_possible:unresolved};
    throw error||unverified('未找到可验证的档位');
  }
  try{
    const r=await visit(url,0);
    timing.evidence.live={state:r.advanced?'passed':'not_verified'};
    if(timing.pipeline&&r.coarse_low&&r.candidate_possible){
      return {...r,evidence:timing.evidence,method:mode,quality:'未能验证',status:'未能验证',retryable:true,note:[...notes,...r.note,'尚有候选未完成验证，冷却后以连续检测复核']};
    }
    if(r.coarse_low&&!r.candidate_possible){
      r.coarse_rejected=true;
      r.note.push(`实际解码高度低于 ${process.env.IPTV_PROBE_MIN_HEIGHT}，且无其他待验证的达标候选档位；提前结束粗筛`);
    }
    return {...r,evidence:timing.evidence,method:mode,status:'保留',note:[...notes,...r.note]};
  }catch(e){
    if(timedOut(e))notes.push('请求超时，未能验证；不据此认定线路失效');
    // A raw TS/FLV stream at the playlist address is a format signal, not a
    // temporary network failure: the service may re-measure it with FFmpeg.
    const formatOnly=STREAM_FORMATS.includes(e.status);
    const unknown=timedOut(e)||e.unverified||['非 HLS','特殊格式'].includes(e.status)||[401,403,429,607].includes(e.httpStatus);
    const retryable=!formatOnly&&(e.retryable===true||[408,425,500,502,503,504,607].includes(e.httpStatus)||(!e.httpStatus&&!e.unverified&&!['非 HLS','特殊格式'].includes(e.status)));
    return {...timing.observeFailure?.(e),evidence:timing.evidence,method:mode,quality:(unknown||formatOnly)?'未能验证':'暂时失败',status:formatOnly?e.status:(unknown?'未能验证':'暂时失败'),httpStatus:e.httpStatus,stage:e.stage,retryAfter:e.retryAfter,upstreamCooldown:e.upstreamCooldown,retryable,retry_deferred:e.retryDeferred,...(e.upstreamCategory?{upstreamCategory:e.upstreamCategory}:{}),...(e.format?{format:e.format}:{}),note:[...notes,e.message],seconds:round(now()-started)};
  }finally{clearInterval(tick);delete timing.observeFailure;}
}
