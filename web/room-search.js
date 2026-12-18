import { button, dateTime, element, externalLink, glyph, present, request } from './ui.js';

const sources = [
  { key: 'assets', title: 'Assets', endpoint: 'search', cursor: 'offset', more: 'More assets' },
  { key: 'messages', title: 'Messages', endpoint: 'message-search', cursor: 'before', more: 'More messages' },
];

export function roomSearch(base, { navigate, openAsset, findMessage, renderMessage }) {
  let current;

  function closeAnd(action) {
    if (!current?.modal.el.open) {
      navigate(action);
      return;
    }
    const { el } = current.modal;
    el.addEventListener('close', () => navigate(action), { once: true });
    el.close();
  }

  function open() {
    if (current?.modal.el.open) {
      current.showResults();
      current.query.select();
      return;
    }
    const modal = present('Search room');
    const field = element('form', '', 'room-search-field');
    const query = element('input');
    query.type = 'search';
    query.maxLength = 1024;
    query.placeholder = 'Search messages, files, and code…';
    query.setAttribute('aria-label', 'Search term');
    field.append(glyph('search'), query);

    const panel = element('div', '', 'room-search-results');
    const status = element('p', '', 'muted');
    status.setAttribute('role', 'status');
    const context = element('div', '', 'chat-context');
    context.hidden = true;
    const session = { modal, query, showResults };
    current = session;
    let revision = 0;
    let timer;
    let pending = false;
    const groups = sources.map((source) => {
      const section = element('section', '', 'room-search-group');
      const heading = element('h3', source.title);
      const list = element('ul', '', 'room-search-list');
      const more = button(source.more, () => loadMore(group), 'quiet');
      section.hidden = more.hidden = true;
      section.append(heading, list, more);
      const group = { ...source, section, list, more };
      return group;
    });
    panel.append(status, ...groups.map(({ section }) => section));
    modal.body.append(field, panel, context);
    query.focus();
    modal.el.addEventListener('close', () => {
      clearTimeout(timer);
      if (current === session) current = undefined;
    }, { once: true });

    function showResults() {
      context.hidden = true;
      field.hidden = panel.hidden = false;
      query.focus();
    }

    function live(ticket) {
      return current === session && modal.el.open && revision === ticket;
    }

    function append(group, page) {
      for (const item of page.items) {
        const row = element('li');
        const hit = item.kind === 'link' ? externalLink('', item.url, 'button room-search-hit')
          : button('', group.key === 'assets'
          ? () => closeAnd(() => openAsset(item.id, item.num, item.path))
          : () => showMessage(item.id), 'room-search-hit');
        if (group.key === 'assets') {
          const kind = item.entry_kind;
          const name = item.path ? item.path.split('/').at(-1) : item.name;
          const detail = item.kind === 'link' ? item.url : item.path ? item.name + '/' + item.path
            : ({ code: 'Code', folder: 'Folder', file: 'File' })[kind] + ' · v' + item.num;
          hit.classList.add('room-search-asset');
          const label = element('span', '', 'room-search-label');
          label.append(element('strong', name), element('span', detail, 'muted'));
          hit.append(glyph(kind), label);
        } else {
          const meta = element('span', '', 'room-search-meta');
          meta.append(element('strong', item.author), element('span', dateTime(item.created)));
          hit.append(meta);
          if (item.excerpt) hit.append(element('span', item.excerpt));
          if (item.files) hit.append(element('span', item.files, 'muted'));
        }
        row.append(hit);
        group.list.append(row);
      }
      group.next = page.next;
      group.more.hidden = page.next === null;
      group.section.hidden = !group.list.children.length;
    }

    async function load(ticket) {
      const term = query.value.trim();
      if (!term) return;
      try {
        const data = await request(base + 'room-search?' + new URLSearchParams({ q: term }));
        if (!live(ticket)) return;
        const matches = data.assets.items.length + data.messages.items.length;
        status.classList.toggle('sr-only', matches > 0);
        status.textContent = matches ? matches + (matches === 1 ? ' result loaded.' : ' results loaded.') : 'No results found.';
        for (const group of groups) append(group, data[group.key]);
      } catch (error) {
        if (!live(ticket)) return;
        status.textContent = '';
        modal.error(error.message);
      } finally {
        if (live(ticket)) pending = false;
      }
    }

    async function loadMore(group) {
      const ticket = revision;
      const params = new URLSearchParams({ q: query.value.trim(), [group.cursor]: group.next });
      try {
        modal.error('');
        const page = await request(base + group.endpoint + '?' + params);
        if (!live(ticket)) return;
        const firstNewResult = group.list.children.length;
        append(group, page);
        if (group.more.hidden) group.list.children[firstNewResult]?.firstElementChild.focus();
      } catch (error) {
        if (live(ticket)) modal.error(error.message);
      }
    }

    async function showMessage(id) {
      const jump = findMessage(id);
      if (jump) return closeAnd(jump);
      const ticket = ++revision;
      try {
        modal.error('');
        const items = await request(base + 'messages?around=' + id);
        if (!live(ticket)) return;
        const back = button('Back to results', showResults, 'quiet');
        const messages = element('ol', '', 'chat-context-messages');
        for (const data of items) {
          const row = renderMessage(data, true);
          if (data.id === id) row.classList.add('context-match');
          messages.append(row);
        }
        context.replaceChildren(back, messages);
        field.hidden = panel.hidden = true;
        context.hidden = false;
        back.focus();
      } catch (error) {
        if (live(ticket)) modal.error(error.message);
      }
    }

    query.addEventListener('input', () => {
      const ticket = ++revision;
      clearTimeout(timer);
      for (const group of groups) {
        group.list.replaceChildren();
        group.section.hidden = true;
      }
      modal.error('');
      pending = Boolean(query.value.trim());
      status.classList.remove('sr-only');
      status.textContent = pending ? 'Searching…' : '';
      if (pending) timer = setTimeout(() => void load(ticket), 180);
    });
    field.addEventListener('submit', (event) => {
      event.preventDefault();
      const first = panel.querySelector('.room-search-hit');
      if (first) first.click();
      else if (pending || query.value.trim()) {
        clearTimeout(timer);
        void load(++revision);
      }
    });
    modal.body.addEventListener('keydown', (event) => {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        modal.el.close();
        return;
      }
      const step = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : 0;
      if (!step || panel.hidden) return;
      const targets = [query, ...panel.querySelectorAll('.room-search-hit')];
      const index = targets.indexOf(event.target);
      if (index < 0 || targets.length === 1) return;
      event.preventDefault();
      targets[(index + step + targets.length) % targets.length].focus();
    });
  }

  return { open, closeAnd, get active() { return Boolean(current?.modal.el.open); } };
}
