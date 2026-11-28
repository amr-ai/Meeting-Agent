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
const goal = document.querySelector('#meeting-goal');
const failuresPanel = document.querySelector('#switch-failures');
const buttons = new Map();
const leaving = new Set();
let selected = null;
let sessions = new Map();
let ready = false;
let joining = false;
let refreshing = false;
let failures = [];

function notify(message, error = false) {
  feedback.textContent = message;
  feedback.dataset.error = String(error);
}

function sessionLabel(status) {
  if (!status) return 'Available';
  if (status === 'switch_departing') return 'Switching · Waiting for departure';
  if (status === 'switch_pending') return 'Switching · Waiting to join';
  if (status === 'departure_unconfirmed') return 'Departure unconfirmed';
  if (status === 'voice_shutdown_unconfirmed') return 'Voice shutdown unconfirmed';
  if (status === 'join_unconfirmed') return 'Bot creation unconfirmed';
  if (status === 'in_waiting_room') return 'Waiting for admission';
  if (status.startsWith('in_call') || status.startsWith('recording_permission_')) return 'In meeting';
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
    const sharing = {STARTING: ' · Starting share', ACTIVE: ' · Sharing', STOPPING: ' · Stopping share',
      FAILED: ' · Share needs attention'}[active?.sharing] ?? '';
    const state = card.querySelector('.meeting-state');
    state.textContent = sessionLabel(active?.status) + sharing;
    state.title = active?.meeting_id ? `Meeting ${active.meeting_id.slice(0, 8)}` : '';
    leave.hidden = !active;
    leave.disabled = leaving.has(id);
  }
  selection.textContent = selected ? `Inviting ${selected.name}` : 'Select a teammate from the roster.';
  send.disabled = !ready || !selected || joining || sessions.has(selected.id);
  send.firstChild.textContent = joining ? 'Sending… ' : 'Send join request ';
  connection.dataset.state = ready ? 'ready' : 'offline';
  connection.lastChild.textContent = ready ? ' Service ready' : ' Service unavailable';
  renderFailures();
}

function renderFailures() {
  failuresPanel.replaceChildren(...failures.map(failure => {
    const row = document.createElement('div');
    const detail = document.createElement('p');
    const name = roster.find(persona => persona.id === failure.persona)?.name ?? 'Persona';
    detail.textContent = `${name} · ${failure.reason}`;
    row.append(detail);
    if (failure.recoverable && selected) {
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = `Rejoin with ${selected.name}`;
      retry.disabled = joining;
      retry.addEventListener('click', async () => {
        joining = true;
        render();
        try {
          await request(`/api/dashboard/${failure.id}/recover`, {persona: selected.id});
          notify('Recovery requested. Admit the bot if your meeting uses a lobby.');
        } catch (error) {
          notify(error.message, true);
        } finally {
          joining = false;
          refresh();
        }
      });
      row.append(retry);
    }
    return row;
  }));
}

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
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

async function refresh() {
  if (refreshing || joining || leaving.size) return;
  refreshing = true;
  try {
    const data = await request('/api/dashboard');
    sessions = new Map(data.sessions.map(session => [session.persona, session]));
    failures = data.switch_failures ?? [];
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
      meeting_goal: goal.value.trim() || null,
    });
    sessions.set(persona.id, session);
    goal.value = '';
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
    notify('The meeting bot has left.');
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
