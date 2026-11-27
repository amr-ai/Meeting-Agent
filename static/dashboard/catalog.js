const resourceTypes = {
  github: 'GitHub', website: 'Website', documentation: 'Documentation', figma: 'Figma', other: 'Other',
};

function fillSelect(select, entries, placeholder) {
  const previous = new Set(Array.from(select.selectedOptions, option => option.value));
  const options = entries.map(([value, label]) => new Option(label, value, false, previous.has(value)));
  if (placeholder !== undefined) options.unshift(new Option(placeholder, ''));
  select.replaceChildren(...options);
  if (!select.multiple) select.value = options.find(option => previous.has(option.value))?.value ?? '';
}

function linkRow(link = {}) {
  const row = document.createElement('div');
  row.className = 'catalog-link';
  for (const [name, title] of [['key', 'Resource key'], ['type', 'Type'], ['label', 'Display label'], ['url', 'URL']]) {
    const label = document.createElement('label');
    label.textContent = title;
    const input = document.createElement(name === 'type' ? 'select' : 'input');
    input.setAttribute('aria-label', title);
    if (name === 'type') {
      for (const [value, text] of Object.entries(resourceTypes)) input.add(new Option(text, value));
    } else {
      input.type = name === 'url' ? 'url' : 'text';
      input.maxLength = {key: 64, label: 160, url: 1024}[name];
      if (name === 'key') input.pattern = '[a-z0-9][a-z0-9_\\-]{0,63}';
      input.required = true;
    }
    input.dataset.resource = name;
    input.value = link[name] ?? (name === 'type' ? 'website' : '');
    label.append(input);
    row.append(label);
  }
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'catalog-button';
  remove.textContent = 'Remove link';
  remove.addEventListener('click', () => row.remove());
  row.append(remove);
  return row;
}

function linksFrom(form) {
  return Array.from(form.querySelectorAll('.catalog-link'), row => Object.fromEntries(
    Array.from(row.querySelectorAll('[data-resource]'), field => [field.dataset.resource, field.value.trim()]),
  ));
}

export class ProjectCatalog {
  constructor(request) {
    this.request = request;
    this.projects = [];
    this.profiles = [];
    this.feedback = document.querySelector('#catalog-feedback');
    this.projectChoice = document.querySelector('#invite-project');
    this.consent = document.createElement('input');
    this.consent.type = 'checkbox';
    document.querySelector('#persist-consent-label').prepend(this.consent);
    document.querySelector('#invite-project-fields').hidden = false;
    document.querySelector('#project-catalog').hidden = false;
    document.querySelector('#catalog-refresh').addEventListener('click', () => void this.load());
    this.projectForm = document.querySelector('#edit-project');
    this.profileForm = document.querySelector('#edit-profile');
    this.bind(this.projectForm, 'projects');
    this.bind(this.profileForm, 'profiles');
  }

  joinOptions() {
    return {project_id: this.projectChoice.value || null, persist_meeting: this.consent.checked};
  }

  resetConsent() {
    this.consent.checked = false;
  }

  async load() {
    try {
      const [{projects}, {profiles}] = await Promise.all([
        this.request('/api/dashboard/projects'), this.request('/api/dashboard/profiles'),
      ]);
      this.projects = projects;
      this.profiles = profiles;
      const options = items => items.map(item => [item.id, item.name]);
      fillSelect(this.projectChoice, options(projects), 'No project');
      fillSelect(this.projectForm.elements.record, options(projects), 'New project');
      fillSelect(this.profileForm.elements.record, options(profiles), 'New profile');
      fillSelect(this.profileForm.elements.projects, options(projects));
      this.populate(this.projectForm, 'projects');
      this.populate(this.profileForm, 'profiles');
      this.feedback.textContent = '';
      return true;
    } catch (error) {
      this.feedback.textContent = error.message;
      return false;
    }
  }

  populate(form, type) {
    const record = this[type].find(item => item.id === form.elements.record.value);
    form.elements.name.value = record?.name ?? '';
    form.querySelector('[data-delete]').disabled = !record;
    if (type === 'projects') {
      form.elements.description.value = record?.description ?? '';
    } else {
      form.elements.role.value = record?.role ?? '';
      form.elements.info.value = JSON.stringify(record?.info ?? {}, null, 2);
      for (const option of form.elements.projects.options) {
        option.selected = Boolean(record?.project_ids.includes(option.value));
      }
    }
    form.querySelector('[data-links]').replaceChildren(...(record?.links ?? record?.external_links ?? []).map(linkRow));
  }

  bind(form, type) {
    const choice = form.elements.record;
    const root = `/api/dashboard/${type}`;
    const rows = form.querySelector('[data-links]');
    choice.addEventListener('change', () => this.populate(form, type));
    form.querySelector('[data-add-link]').addEventListener('click', () => {
      if (rows.children.length >= 32) {
        this.feedback.textContent = 'A record can have up to 32 links.';
        return;
      }
      const row = linkRow();
      rows.append(row);
      row.querySelector('input').focus();
    });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const submit = form.querySelector('[type="submit"]');
      if (submit.disabled) return;
      submit.disabled = true;
      try {
        const name = form.elements.name.value.trim();
        const links = linksFrom(form);
        const body = type === 'projects'
          ? {name, description: form.elements.description.value.trim(), links}
          : {name, role: form.elements.role.value.trim(), info: JSON.parse(form.elements.info.value || '{}'),
            project_ids: Array.from(form.elements.projects.selectedOptions, option => option.value),
            external_links: links};
        const id = choice.value;
        const saved = await this.request(id ? `${root}/${id}` : root, body, id ? 'PUT' : 'POST');
        if (await this.load()) {
          choice.value = saved.id;
          this.populate(form, type);
          this.feedback.textContent = 'Saved.';
        }
      } catch (error) {
        this.feedback.textContent = error instanceof SyntaxError ? 'Profile information must be valid JSON.' : error.message;
      } finally {
        submit.disabled = false;
      }
    });
    const remove = form.querySelector('[data-delete]');
    remove.addEventListener('click', async () => {
      const id = choice.value;
      if (!id || !window.confirm(`Delete “${form.elements.name.value}”?`)) return;
      remove.disabled = true;
      try {
        await this.request(`${root}/${id}`, undefined, 'DELETE');
        if (await this.load()) this.feedback.textContent = 'Deleted.';
      } catch (error) {
        this.feedback.textContent = error.message;
        remove.disabled = false;
      }
    });
  }
}
