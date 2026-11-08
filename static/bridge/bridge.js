import {AudioConnection} from '../media.js';
const token = location.hash.slice(1); history.replaceState(null, '', location.pathname);
const status = text => document.querySelector('#status').textContent = text;
const connection = new AudioConnection(token, status, {measureLatency:true});
if (!token) status('Missing bridge session');
else connection.connect().catch(async error => { await connection.close(); status(error.message); });
window.addEventListener('pagehide', () => connection.close());
