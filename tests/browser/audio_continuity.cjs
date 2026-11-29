const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const mediaSource = fs.readFileSync('static/media.js','utf8').replace(/^import .*;\r?\n/gm,'')
  .replace('export class AudioConnection','class AudioConnection');

function setup(fetch = async () => { throw Error('Unexpected fetch'); }) {
  const timers = [];
  class Room {
    constructor() {
      this.remoteParticipants = new Map();
      this.localParticipant = {publishData:async () => {}, publishTrack:async () => ({track:{}})};
    }
    async connect() { this.connections = (this.connections || 0) + 1; }
    async disconnect() { this.disconnected = true; }
    removeAllListeners() {}
  }
  const events = new Proxy({}, {get:(_target, name) => name});
  const context = vm.createContext({Room, RoomEvent:events,
    Track:{Source:{Microphone:'microphone',Unknown:'unknown'}, Kind:{Audio:'audio'}},
    ParticipantKind:{AGENT:'agent'}, AudioLatencyProbe:class {}, TextEncoder, console, fetch,
    document:{querySelector:() => ({})}, navigator:{mediaDevices:{}},
    setTimeout:fn => { timers.push(fn); return 1; }, clearTimeout:() => {},
    setInterval:() => 1, clearInterval:() => {}});
  vm.runInContext(mediaSource + '\nglobalThis.AudioConnection = AudioConnection;', context);
  return {context, timers, connection:new context.AudioConnection('scoped-token', () => {})};
}

test('transient renewal failure retains audio and retries', async () => {
  let count = 0;
  const {connection:c,timers} = setup(async () => ++count === 1 ? {ok:false,status:503} :
    {ok:true,json:async () => ({bridge_token:'renewed',renew_after_seconds:30})});
  c.scheduleRenewal(0);
  await timers.shift()();
  assert.equal(c.closed,false);
  assert.equal(timers.length,1);
  await timers.shift()();
  assert.equal(c.token,'renewed');
  assert.equal(c.closed,false);
});

test('missing agent is ensured without reconnecting or recapturing input', async () => {
  const {connection:c,timers} = setup();
  c.agentIdentity = 'agent';
  let ensures = 0;
  c.credentials = async () => { ensures++; };
  c.recoverAgent();
  await timers.shift()();
  assert.equal(ensures,1);
  assert.equal(c.closed,false);
  assert.equal(c.room.connections,undefined);
  c.room.remoteParticipants.set('agent',{});
  await timers.shift()();
  assert.equal(ensures,1);
});

test('agent recovery retains input on transient failure and stops on close', async () => {
  const {connection:c,timers} = setup();
  let ensures = 0;
  c.credentials = async () => { ensures++; throw Error('API restarting'); };
  c.recoverAgent();
  await timers.shift()();
  assert.equal(c.closed,false);
  await c.close();
  await timers.shift()();
  assert.equal(ensures,1);
});

test('bridge reconnects after more than six failures without stopping agent', async () => {
  const {connection:c,context} = setup();
  context.setTimeout = fn => { queueMicrotask(fn); return 1; };
  let attempts = 0;
  c.credentials = async () => {
    if (++attempts <= 7) throw Error('Transient network loss');
    return {server_url:'server',participant_token:'scoped'};
  };
  c.publishInput = async () => {};
  await c.recover();
  assert.equal(attempts,8);
  assert.equal(c.closed,false);
  assert.equal(c.room.connections,1);
});

test('terminal authorization failure stops retrying', async () => {
  const {connection:c,context} = setup();
  context.setTimeout = fn => { queueMicrotask(fn); return 1; };
  c.credentials = async () => { const error = Error('Expired'); error.terminal = true; throw error; };
  await c.recover();
  assert.equal(c.closed,true);
  assert.equal(c.room.disconnected,true);
});

test('concurrent reconnect and track-end capture create only one stream', async () => {
  const {connection:c,context} = setup();
  let resolve, captures = 0;
  const stream = {getAudioTracks:() => [{addEventListener:() => {},muted:false}],getTracks:() => []};
  context.navigator.mediaDevices.getUserMedia = () => { captures++; return new Promise(r => {resolve=r;}); };
  const first = c.publishInput(), second = c.publishInput();
  assert.equal(captures,1);
  resolve(stream);
  await Promise.all([first,second]);
  assert.ok(c.inputTrack);
});

test('temporary capture failure retries on existing connected room', async () => {
  const {connection:c,context} = setup();
  context.setTimeout = fn => { queueMicrotask(fn); return 1; };
  c.room.state = 'connected';
  c.credentials = async () => ({server_url:'server',participant_token:'scoped'});
  let captures = 0;
  c.publishInput = async () => { if (++captures === 1) throw Error('Virtual microphone not ready'); };
  await c.recover();
  assert.equal(captures,2);
  assert.equal(c.closed,false);
  assert.equal(c.room.connections,undefined);
});

test('renewed scoped bridge token survives reload without staying in URL', async () => {
  const stored = new Map(), tokens = [];
  class AudioConnection {
    constructor(token,status,options) { tokens.push(token); this.options=options; }
    async connect() { this.options.onSessionToken('renewed'); }
  }
  const source = fs.readFileSync('static/bridge/bridge.js','utf8').replace(/^import .*;\r?\n/gm,'');
  for (const hash of ['#initial','']) {
    const location = {hash,pathname:'/bridge'};
    const body = {dataset:{}};
    vm.runInNewContext(source, {AudioConnection,location,
      sessionStorage:{getItem:key=>stored.get(key),setItem:(key,value)=>stored.set(key,value)},
      history:{replaceState:()=>{location.hash='';}},document:{body,querySelector:()=>({})},window:{addEventListener:()=>{}}});
    await Promise.resolve();
    assert.equal(location.hash,'');
    assert.equal(body.dataset.state,'connected');
  }
  assert.deepEqual(tokens,['initial','renewed']);
});

test('the local demo starts playback and the microphone connection only after a click', async () => {
  const calls = [];
  let start;
  const button = {hidden:true, addEventListener:(_event, handler) => { start = handler; }};
  class AudioConnection {
    room = {startAudio:async () => { calls.push('playback'); }};
    async connect() { calls.push('connect'); }
  }
  const source = fs.readFileSync('static/bridge/bridge.js','utf8').replace(/^import .*;\r?\n/gm,'');
  const location = {hash:'#local', pathname:'/bridge', search:'?persona=adam&mic=1'};
  const body = {dataset:{}};
  vm.runInNewContext(source, {AudioConnection,location,sessionStorage:{setItem:()=>{}},
    history:{replaceState:()=>{location.hash='';}},
    document:{body,querySelector:selector=>selector === '#demo-mic' ? button : {}},
    window:{addEventListener:()=>{}}});
  assert.equal(button.hidden,false);
  assert.deepEqual(calls,[]);
  start();
  await Promise.resolve();
  assert.deepEqual(calls,['playback','connect']);
  assert.equal(button.hidden,true);
  assert.equal(body.dataset.state,'connected');
});

test('agent output starts even when the SDK audio unlock rejects', async () => {
  const {connection:c} = setup();
  const stages = [];
  c.onPlaybackState = stage => stages.push(stage);
  c.room.startAudio = async () => { throw Error('SDK audio unlock rejected'); };
  c.audio.play = async () => { c.audio.paused = false; };
  c.audio.paused = true;
  c.audio.muted = true;
  const track = {attach:() => {}, detach:() => {}};
  await c.attach(track);
  assert.deepEqual(stages,['attached','playing']);
  assert.equal(c.audio.muted,false);
  assert.equal(c.audio.volume,1);
});

test('replacement audio attaches from the subscription event before the publication is populated', async () => {
  const {connection:c} = setup();
  const callbacks = new Map();
  c.room.on = (name, handler) => callbacks.set(name, handler);
  c.audio.addEventListener = () => {};
  c.credentials = async () => ({});
  c.publishInput = async () => {};
  c.agentIdentity = 'replacement';
  c.attach = track => { c.attached = track; };
  await c.connect();
  const audio = {};
  const publication = {kind:'audio', source:'unknown', trackName:'roomio_audio'};
  const subscribed = callbacks.get('TrackSubscribed');
  subscribed(audio, publication, {identity:'outgoing',kind:'agent'});
  subscribed(audio, {...publication,trackName:'other'}, {identity:'replacement',kind:'agent'});
  assert.equal(c.attached,null);
  subscribed(audio, publication, {identity:'replacement',kind:'agent'});
  assert.equal(c.attached,audio);
});

test('output watcher reconciles a late track without reconnecting or republishing input', async () => {
  const {connection:c,timers} = setup();
  c.agentIdentity = 'replacement';
  c.attach = track => { c.attached = track; };
  c.watchAgentOutput();
  timers.shift()();
  const track = {};
  c.room.remoteParticipants.set(c.agentIdentity, {identity:c.agentIdentity,kind:'agent',
    trackPublications:new Map([['output',{kind:'audio',source:'microphone',track,setSubscribed:() => {}}]])});
  timers.shift()();
  assert.equal(c.attached,track);
  assert.equal(timers.length,0);
  assert.equal(c.inputTrack,undefined);
  assert.equal(c.room.connections,undefined);
});

test('blocked playback retries on the same track without recapturing the microphone', async () => {
  const {connection:c,timers} = setup();
  let attempts = 0, attachments = 0;
  c.room.startAudio = async () => {};
  c.audio.paused = true;
  c.audio.play = async () => {
    if (++attempts === 1) throw Error('Initial autoplay denied');
    c.audio.paused = false;
  };
  const published = [];
  c.room.localParticipant.publishData = async (data, options) => {
    published.push([options.topic, JSON.parse(Buffer.from(data)).stage]);
  };
  await c.attach({attach:() => { attachments++; }, detach:() => {}});
  assert.equal(c.outputState,'blocked');
  await timers.shift()();
  assert.deepEqual(published,[
    ['output-audio-health','attached'], ['output-audio-health','blocked'], ['output-audio-health','playing'],
  ]);
  assert.equal(attachments,1);
  assert.equal(c.inputTrack,undefined);
});

test('Chromium plays and decodes the meeting bridge output element', async t => {
  let chromium;
  try { ({chromium} = require('playwright')); } catch { t.skip('Install the locked Playwright runtime'); return; }
  const browser = await chromium.launch({channel:'chrome-for-testing', args:['--autoplay-policy=no-user-gesture-required']});
  try {
    const page = await browser.newPage();
    await page.setContent('<audio id="audio" autoplay muted></audio>');
    await page.evaluate(source => {
      window.Room = class {
        localParticipant = {publishData:async () => {}};
        async startAudio() { throw Error('Simulated SDK unlock failure'); }
      };
      window.AudioConnection = new Function(source + ';return AudioConnection;')();
    }, mediaSource);
    const result = await page.evaluate(async () => {
      const source = new AudioContext();
      const stream = source.createMediaStreamDestination();
      const oscillator = source.createOscillator();
      oscillator.connect(stream);
      oscillator.start();
      await source.resume();
      const bridge = new window.AudioConnection('fixture', () => {});
      await bridge.attach({
        mediaStreamTrack:stream.stream.getAudioTracks()[0],
        attach:element => { element.srcObject = stream.stream; },
      });
      const capture = source.createMediaStreamSource(bridge.audio.captureStream());
      const signal = source.createAnalyser();
      const sink = source.createGain();
      sink.gain.value = 0;
      capture.connect(signal).connect(sink).connect(source.destination);
      const samples = new Float32Array(signal.fftSize);
      let peak = 0;
      for (let retry = 0; retry < 20 && peak < .1; retry++) {
        await new Promise(resolve => setTimeout(resolve, 20));
        signal.getFloatTimeDomainData(samples);
        peak = samples.reduce((value, sample) => Math.max(value, Math.abs(sample)), 0);
      }
      const outcome = {playing:bridge.outputState === 'playing', paused:bridge.audio.paused,
        muted:bridge.audio.muted, peak};
      await source.close();
      return outcome;
    });
    assert.equal(result.playing,true);
    assert.equal(result.paused,false);
    assert.equal(result.muted,false);
    assert.ok(result.peak > .1, 'decoded signal should reach the playing audio element');
  } finally {
    await browser.close();
  }
});
