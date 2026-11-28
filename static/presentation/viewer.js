const viewport = document.querySelector('#viewport');
const status = document.querySelector('#status');
const session = new URLSearchParams(location.search).get('session');
const remote = location.pathname === '/presentation/recall';
const remotePath = /^\/ws\/presentation\/recall\/[a-f0-9-]{36}$/;
const storageKey = 'recallPresentationSocket';
let bootstrap = remote ? location.hash.slice(1) : '';
if (remote && location.hash) {
  history.replaceState(null, '', location.pathname);
  sessionStorage.removeItem(storageKey);
}
const messages = {
  waiting: 'Waiting for the browser to open…', closed: 'Browser closed',
  unavailable: 'Browser preview unavailable', ended: 'Presentation ended',
};
let socket, timer, stopped = false, displayed, retry = 300, failures = 0;

function show(text) {
  status.textContent = text;
  status.hidden = !text;
}

function clearImage() {
  if (!displayed) return;
  displayed.remove();
  URL.revokeObjectURL(displayed.src);
  displayed = undefined;
}

function reconnect() {
  if (stopped) return;
  if (remote && ++failures >= 10) {
    endRemote();
    return;
  }
  clearTimeout(timer);
  timer = setTimeout(connect, retry);
  retry = Math.min(retry * 2, 5000);
}

const frame = () => new Promise(resolve => requestAnimationFrame(resolve));

function endRemote() {
  sessionStorage.removeItem(storageKey);
  stopped = true;
  clearImage();
  show('Presentation ended or unavailable');
}

async function remoteTicket() {
  if (bootstrap) {
    const body = JSON.stringify({bootstrap});
    bootstrap = '';
    const response = await fetch('/api/presentation/recall/redeem', {
      method: 'POST', cache: 'no-store', headers: {'Content-Type': 'application/json'}, body,
    });
    if (!response.ok) return null;
    const {socket: path} = await response.json();
    if (remotePath.test(path)) sessionStorage.setItem(storageKey, path);
  }
  const path = sessionStorage.getItem(storageKey);
  return path && remotePath.test(path) ? {socket: path} : null;
}

async function connect() {
  try {
    let ticket;
    if (remote) {
      ticket = await remoteTicket();
      if (!ticket) {
        endRemote();
        return;
      }
    } else {
      const response = await fetch('/api/presentation/ticket', {
        method: 'POST', cache: 'no-store', headers: {'Content-Type': 'application/json', 'X-Meeting-Dashboard': '1'},
        body: JSON.stringify({sid: session}),
      });
      if (stopped) return;
      if (!response.ok) {
        clearImage();
        show(response.status === 409 ? 'Open the preview for a specific session.' : 'Waiting for an active session…');
        reconnect();
        return;
      }
      ticket = await response.json();
    }
    const {token, socket: path} = ticket;
    if (stopped) return;
    const url = new URL(path, location.origin);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const connection = socket = new WebSocket(url);
    connection.binaryType = 'arraybuffer';
    let ready = false, seen = -1;
    if (!remote) connection.onopen = () => connection.send(JSON.stringify({type: 'auth', token}));
    connection.onmessage = async event => {
      if (connection !== socket || stopped) return;
      if (typeof event.data === 'string') {
        const control = JSON.parse(event.data);
        if (control.type === 'ready') {
          ready = true;
          failures = 0;
          retry = 300;
        } else if (ready && Number.isSafeInteger(control.revision) && control.revision > seen) {
          seen = control.revision;
          clearImage();
          show(messages[control.type] || 'Waiting for a browser update…');
        }
        return;
      }
      if (!ready || event.data.byteLength <= 8) return;
      const revision = Number(new DataView(event.data).getBigUint64(0));
      if (!Number.isSafeInteger(revision) || revision <= seen) return;
      seen = revision;
      const started = performance.now();
      const image = new Image();
      image.alt = 'Current browser viewport';
      image.src = URL.createObjectURL(new Blob([event.data.slice(8)], {type: 'image/png'}));
      try {
        await image.decode();
        if (connection !== socket || seen !== revision || stopped) return;
        clearImage();
        displayed = image;
        viewport.append(image);
        show('');
        // A decoded image enters the DOM before two animation callbacks. ACK only from a visible document.
        await frame();
        await frame();
        if (connection === socket && seen === revision && displayed === image && !stopped
            && document.visibilityState === 'visible' && image.clientWidth > 0 && image.clientHeight > 0
            && connection.readyState === WebSocket.OPEN) {
          connection.send(JSON.stringify({type: 'rendered', revision,
            render_ms: Math.round((performance.now() - started) * 100) / 100}));
        }
      } catch {
        if (connection === socket && seen === revision) show('Browser preview unavailable');
      } finally {
        if (displayed !== image) URL.revokeObjectURL(image.src);
      }
    };
    connection.onclose = event => {
      if (connection !== socket || stopped) return;
      socket = undefined;
      if (remote && (event.code === 4004 || event.code === 1008)) {
        endRemote();
        return;
      }
      if (remote || event.code === 4004 || event.code === 1008) {
        clearImage();
      }
      show(event.code === 4004 ? 'Presentation ended' : 'Reconnecting…');
      reconnect();
    };
  } catch {
    show('Reconnecting…');
    reconnect();
  }
}

window.addEventListener('pagehide', () => {
  stopped = true;
  clearTimeout(timer);
  socket?.close();
  clearImage();
});
connect();
