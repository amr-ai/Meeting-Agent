import {AudioConnection} from '../media.js';
const slot = `meeting-voice-bridge-session${location.search || ''}`;
let token = location.hash.slice(1);
try { token ||= sessionStorage.getItem(slot) || ''; if (token) sessionStorage.setItem(slot, token); } catch {}
history.replaceState(null, '', location.pathname + (location.search || ''));
const setState = state => document.body.dataset.state = state;
const status = text => document.querySelector('#status').textContent = text;
const microphoneDemo = /(?:[?&])mic=1(?:&|$)/.test(location.search);
const enableAudio = document.querySelector('#enable-audio');
const connection = new AudioConnection(token, status, {
  measureLatency:true,
  onSessionToken:value => { try { sessionStorage.setItem(slot, value); } catch {} },
  onPlaybackState: state => {
    document.body.dataset.playback = state;
    if (microphoneDemo && enableAudio) enableAudio.hidden = state !== 'blocked';
  },
});
if (microphoneDemo) enableAudio?.addEventListener?.('click', () => connection.resumePlayback());
const connect = () => connection.connect().then(() => setState('connected')).catch(async error => {
  status(error.message); setState(error.terminal ? 'error' : 'connecting');
  if (error.terminal) await connection.close();
  else await connection.recover();
});
if (!token) { status('Missing bridge session'); setState('error'); }
else if (microphoneDemo) {
  const start = document.querySelector('#demo-mic');
  start.hidden = false;
  status('Press Start microphone, then allow microphone access.');
  start.addEventListener('click', () => {
    start.hidden = true;
    connection.room.startAudio().catch(() => {});
    connect();
  }, {once:true});
} else connect();
window.addEventListener('pagehide', () => connection.close());
