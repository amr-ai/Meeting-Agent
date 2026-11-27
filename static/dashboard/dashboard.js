import {ProjectCatalog} from './catalog.js';

const roster = [
  {id: 'khaled', name: 'Khaled', role: 'AI meeting assistant'},
  {id: 'mariam', name: 'Mariam', role: 'Client representative'},
  {id: 'youssef', name: 'Youssef', role: 'Project manager', avatar: 'Yousef.png'},
  {id: 'adam', name: 'Adam', role: 'Technical lead'},
];

const form = document.querySelector('#invite');
const cards = document.querySelector('#cards');
const selection = document.querySelector('#selection');
const send = document.querySelector('#send');
const feedback = document.querySelector('#feedback');
const connection = document.querySelector('#connection');
const buttons = new Map();
const leaving = new Set();
let selected = null;
let sessions = new Map();
let ready = false;
let joining = false;
let refreshing = false;

function notify(message, error = false) {
  feedback.textContent = message;
  feedback.dataset.error = String(error);
}

function sessionLabel(status) {
  if (!status) return 'Available';
  if (status === 'in_waiting_room') return 'Waiting for admission';
  if (status.startsWith('in_call')) return 'In meeting';
  return 'Join requested';
}

for (const persona of roster) {
  const card = document.createElement('article');
  card.className = 'card';
  card.dataset.persona = persona.id;
  card.innerHTML = `
    <button class="persona" type="button" aria-pressed="false">
      <span class="portrait-frame"><img src="/avatars/${persona.avatar || persona.name + '.png'}" alt=""></span>
      <span class="choice" aria-hidden="true"></span>
      <span class="card-copy"><strong>${persona.name}</strong><span>${persona.role}</span></span>
    </button>
    <div class="card-footer"><span class="meeting-state"></span><button class="leave" type="button" hidden>Leave</button></div>`;
  const button = card.querySelector('.persona');
  const leave = card.querySelector('.leave');
  leave.setAttribute('aria-label', `Remove ${persona.name} from the meeting`);
  button.addEventListener('click', () => {
    selected = persona;
    notify('');
    render();
  });
  leave.addEventListener('click', () => leaveMeeting(persona));
  buttons.set(persona.id, {card, button, leave});
  cards.append(card);
}

function render() {
  for (const [id, {card, button, leave}] of buttons) {
    const active = sessions.get(id);
    const checked = selected?.id === id;
    card.dataset.selected = String(checked);
    card.dataset.active = String(Boolean(active));
    button.setAttribute('aria-pressed', String(checked));
    card.querySelector('.choice').textContent = checked ? '✓' : '';
    card.querySelector('.meeting-state').textContent = sessionLabel(active?.status);
    leave.hidden = !active;
    leave.disabled = leaving.has(id);
  }
  selection.textContent = selected ? `Inviting ${selected.name}` : 'Select a teammate from the roster.';
  send.disabled = !ready || !selected || joining || sessions.has(selected.id);
  send.firstChild.textContent = joining ? 'Sending… ' : 'Send join request ';
  connection.dataset.state = ready ? 'ready' : 'offline';
  connection.lastChild.textContent = ready ? ' Service ready' : ' Service unavailable';
}

async function request(path, body, method = body === undefined ? 'GET' : 'POST') {
  const options = method === 'GET' ? {} : {
    method,
    headers: {'Content-Type': 'application/json', 'X-Meeting-Dashboard': '1'},
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) {
    const message = typeof data.detail === 'string' ? data.detail :
      data.detail?.[0]?.msg ?? 'Check the form and try again.';
    throw new Error(message);
  }
  return data;
}

let catalog;

async function refresh() {
  if (refreshing || joining || leaving.size) return;
  refreshing = true;
  try {
    const data = await request('/api/dashboard');
    sessions = new Map(data.sessions.map(session => [session.persona, session]));
    if (data.projects_enabled && !catalog) {
      catalog = new ProjectCatalog(request);
      void catalog.load();
    }
    ready = true;
  } catch {
    ready = false;
  } finally {
    refreshing = false;
    render();
  }
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (send.disabled) return;
  const persona = selected;
  joining = true;
  notify('');
  render();
  try {
    const session = await request('/api/dashboard/join', {
      meeting_url: document.querySelector('#meeting-url').value.trim(),
      consent_confirmed: true,
      persona: persona.id,
      ...catalog?.joinOptions(),
    });
    sessions.set(persona.id, session);
    catalog?.resetConsent();
    notify(`${persona.name}'s join request was sent.`);
  } catch (error) {
    notify(error.message, true);
  } finally {
    joining = false;
    render();
    refresh();
  }
});

async function leaveMeeting(persona) {
  const session = sessions.get(persona.id);
  if (!session || leaving.has(persona.id)) return;
  leaving.add(persona.id);
  notify('');
  render();
  try {
    await request(`/api/dashboard/${session.id}/leave`, {});
    sessions.delete(persona.id);
    notify(`${persona.name} left the meeting.`);
  } catch (error) {
    notify(error.message, true);
  } finally {
    leaving.delete(persona.id);
    render();
    refresh();
  }
}

render();
refresh();
setInterval(refresh, 3000);
