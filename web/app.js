import { $, element, button, link, request, run, formAction, notify, showError, present, choose,
  copyText, dateTime, codeBlock, selectLanguage, snippetPicker, iconControl, formatBytes, glyph } from './ui.js';

const viewIds = ['join-view', 'room-view', 'login-view', 'admin-view', 'account-login-view', 'account-view'];
const roomLink = (code) => '/r/' + code;
const fullLink = (code) => new URL(roomLink(code), location.origin).href;
const roomAPI = (code) => '/api/room/' + code + '/';
const adminAPI = '/api/admin/';
const adminRoomAPI = (code) => adminAPI + 'rooms/' + code;
const accountAPI = '/api/account/';
const accountRoomAPI = (code) => accountAPI + 'rooms/' + code;
const digits = (value) => value.replace(/[^0-9]/g, '').slice(0, 6);
const formatCode = (value) => value.length > 3 ? value.slice(0, 3) + ' - ' + value.slice(3) : value;
const shortTime = new Intl.DateTimeFormat('en-GB', { timeStyle: 'short' });
const shortDay = new Intl.DateTimeFormat('en-GB', { dateStyle: 'long' });
const roomHistoryKey = 'tempchat.recent-rooms';
const roomHistoryLimit = 25;
const validHistoryId = (id) => typeof id === 'string' && /^[0-9a-f]{32}$/.test(id);
document.addEventListener('pointerdown', () => { document.documentElement.dataset.pointer = ''; }, true);
document.addEventListener('keydown', (event) => {
  if (event.key === 'Tab') delete document.documentElement.dataset.pointer;
}, true);

function roomHistory() {
  try {
    const ids = JSON.parse(localStorage.getItem(roomHistoryKey));
    return Array.isArray(ids) ? [...new Set(ids.filter(validHistoryId))].slice(0, roomHistoryLimit) : [];
  } catch {
    return [];
  }
}

function saveRoomHistory(ids) {
  try {
    localStorage.setItem(roomHistoryKey, JSON.stringify(ids));
  } catch {
    // Local storage can be unavailable in the browser.
  }
}

function rememberRoom(id) {
  if (validHistoryId(id)) {
    const ids = roomHistory();
    if (ids[0] !== id) saveRoomHistory([id, ...ids.filter((saved) => saved !== id)].slice(0, roomHistoryLimit));
  }
}

function showRecentRooms() {
  const section = $('recent-rooms');
  const list = $('recent-room-list');
  const error = $('recent-room-error');
  let rendered = [];
  let renderKey = '';
  let generation = 0;

  function render(rooms, failed = false) {
    const key = JSON.stringify([rooms, failed]);
    if (key === renderKey) return;
    renderKey = key;
    rendered = rooms;
    section.hidden = !rooms.length && !failed;
    $('landing-intro').hidden = !section.hidden;
    error.hidden = !failed;
    list.replaceChildren(...rooms.map(({ history_id, code, title }, index) => {
      const row = element('li', '', 'recent-room');
      const open = link('', roomLink(code), 'recent-room-link');
      open.append(element('strong', title), element('span', formatCode(code), 'recent-room-code mono'), glyph('right'));
      const forget = iconControl(button('', () => {
        saveRoomHistory(roomHistory().filter((id) => id !== history_id));
        render(rendered.filter((room) => room.history_id !== history_id));
        const next = list.children[Math.min(index, list.children.length - 1)]?.querySelector('a');
        (next ?? $('join-code')).focus();
        void refresh();
      }, 'quiet'), 'close', 'Forget ' + title);
      row.append(open, forget);
      return row;
    }));
  }

  async function refresh() {
    const ticket = ++generation;
    const ids = roomHistory();
    if (!ids.length) {
      render([]);
      return;
    }
    try {
      const { rooms } = await request('/api/recent-rooms', { method: 'POST', data: { history_ids: ids } });
      if (ticket !== generation) return;
      const checked = new Set(ids);
      const open = new Map(rooms.map((room) => [room.history_id, room]));
      const current = roomHistory();
      const remaining = current.filter((id) => !checked.has(id) || open.has(id));
      if (remaining.length !== current.length) saveRoomHistory(remaining);
      render(remaining.filter((id) => open.has(id)).map((id) => open.get(id)));
    } catch {
      if (ticket === generation) render([], true);
    }
  }

  window.addEventListener('storage', (event) => {
    if (event.key === null || event.key === roomHistoryKey) void refresh();
  });
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) void refresh();
  });
  window.addEventListener('online', refresh);
  const refreshVisible = () => { if (!document.hidden) void refresh(); };
  document.addEventListener('visibilitychange', refreshVisible);
  setInterval(refreshVisible, 30_000);
  void refresh();
}

function localDateValue(epoch) {
  const date = new Date(epoch * 1000);
  const pad = (value) => String(value).padStart(2, '0');
  return String(date.getFullYear()).padStart(4, '0') + '-' + pad(date.getMonth() + 1) + '-' +
    pad(date.getDate()) + 'T' + pad(date.getHours()) + ':' + pad(date.getMinutes());
}

function closureDraft({ hours, close_at }) {
  return { mode: close_at == null ? 'idle' : 'scheduled', hours: String(hours),
    date: close_at == null ? '' : localDateValue(close_at) };
}

function sameClosure(left, right) {
  return left.mode === right.mode && left.hours === right.hours && left.date === right.date;
}

function closureFields(prefix) {
  const node = element('div', '', 'expiry-fields');
  const mode = element('select');
  for (const [value, text] of [['idle', 'After everyone leaves'], ['scheduled', 'At a specific date and time']]) {
    const option = element('option', text);
    option.value = value;
    mode.append(option);
  }
  const hours = element('input');
  hours.type = 'number';
  hours.min = '1';
  hours.max = '8760';
  hours.step = '1';
  hours.required = true;
  const date = element('input');
  date.type = 'datetime-local';
  date.required = true;
  const modeField = wrap('mode', 'Automatically close', mode);
  const idleField = wrap('hours', 'Hours after everyone leaves', hours, '1 to 8,760 hours.');
  const dateField = wrap('date', 'Closing date and time', date,
    'Time zone: ' + Intl.DateTimeFormat().resolvedOptions().timeZone);
  node.append(modeField, idleField, dateField);
  mode.addEventListener('change', reflectMode);
  fill({ hours: 24, close_at: null });

  function wrap(key, title, control, hint) {
    const group = element('div', '', 'expiry-field');
    const label = element('label', title);
    control.id = prefix + '-' + key;
    label.htmlFor = control.id;
    group.append(label, control);
    if (hint) {
      const help = element('p', hint, 'muted');
      help.id = control.id + '-hint';
      control.setAttribute('aria-describedby', help.id);
      group.append(help);
    }
    return group;
  }

  function reflectMode() {
    const fixed = mode.value === 'scheduled';
    hours.disabled = idleField.hidden = fixed;
    date.disabled = dateField.hidden = !fixed;
  }

  function fill(room) {
    const draft = closureDraft(room);
    mode.value = draft.mode;
    hours.value = draft.hours;
    date.value = draft.date;
    reflectMode();
  }

  function read(previous) {
    if (mode.value === 'scheduled') {
      if (previous?.close_at != null && date.value === localDateValue(previous.close_at)) return {};
      const epoch = new Date(date.value).getTime() / 1000;
      if (!Number.isFinite(epoch) || localDateValue(epoch) !== date.value) {
        throw new Error('Choose a valid date and time in your time zone.');
      }
      return { close_at: epoch };
    }
    if (previous?.close_at === null && hours.valueAsNumber === previous.hours) return {};
    return { hours: hours.valueAsNumber, close_at: null };
  }

  return { node, fill, read, draft: () => ({ mode: mode.value, hours: hours.value, date: date.value }) };
}

function view(id) {
  for (const panel of viewIds) $(panel).hidden = panel !== id;
  const dashboard = id !== 'join-view' && id !== 'room-view';
  $('nav-link').href = dashboard ? '/' : '/admin';
  $('nav-link').textContent = dashboard ? 'Join room' : 'Admin panel';
}

function showJoin(code = '', message = '') {
  view('join-view');
  $('join-code').value = formatCode(code);
  showError($('join-error'), message);
}

$('join-code').addEventListener('input', (event) => {
  const field = event.currentTarget;
  const left = digits(field.value.slice(0, field.selectionStart)).length;
  field.value = formatCode(digits(field.value));
  const position = left + (left > 3 ? 3 : 0);
  field.setSelectionRange(position, position);
});

formAction($('join-form'), async () => {
  showError($('join-error'));
  const code = digits($('join-code').value);
  const result = await request(roomAPI(code) + 'join', { method: 'POST', data: { nick: $('join-nick').value } });
  rememberRoom(result.history_id);
  if (location.pathname === roomLink(code)) location.reload();
  else location.assign(roomLink(code) + location.hash);
}, (message) => showError($('join-error'), message));

async function activateRoom(code, initial) {
  const [files, { markdownHtml }, { roomSearch }] = await Promise.all([
    import('./files.js'), import('./markdown.mjs'), import('./room-search.js'),
  ]);
  const { resources, uploadPickers, assetCover, attachmentSize, limitAttachments,
    resolveShareConflicts, shareAttachments, readDrop } = files;
  rememberRoom(initial.room.history_id);
  view('room-view');
  const base = roomAPI(code);
  const scroller = $('messages-scroll');
  const list = $('messages');
  const older = $('load-older');
  const latest = $('jump-latest');
  const input = $('message-text');
  const form = $('message-form');
  const submitMessage = form.querySelector('button[type=submit]');
  const uploadProgress = $('chat-upload-progress');
  const searchButton = $('room-search');
  const attachMenu = $('attach-menu');
  const attachToggle = $('attach-toggle');
  const galleryAdd = $('gallery-add');
  const galleryAddToggle = $('gallery-add-toggle');
  const pending = $('pending-attachments');
  const codeModeControl = $('code-mode');
  const snippetName = $('snippet-title');
  const language = $('language');
  const chat = $('chat-screen');
  const gallery = $('gallery-screen');
  const assetScreen = $('asset-screen');
  const nav = $('room-nav');
  const tabIndicator = $('room-tab-indicator');
  const roomTabs = Array.from(nav.querySelectorAll('a'));
  const navResize = new ResizeObserver(() => placeTabIndicator(nav.querySelector('[aria-current]')));
  const management = $('manage-screen');
  const manageLink = $('manage-link');
  const settingsName = $('manage-name');
  const expiry = closureFields('manage');
  $('manage-expiry').append(expiry.node);
  const assets = resources(base, refreshSoon, hideUpload, deleteUpload);
  const search = roomSearch(base, {
    navigate(action) {
      if (!assets.finishEditing(action)) action();
    },
    openAsset: assets.openAsset,
    findMessage: findChatMessage,
    renderMessage: message,
  });
  let mode = 'text';
  let attachments = [];
  let picking = false;
  let sendingAttachments = false;
  let last = 0;
  let first = 0;
  let catalogRevision = null;
  let uploadRevision = initial.room.upload_revision;
  let timer;
  let alive = true;
  let polling = false;
  let refreshPending = false;
  let savedScroll = 0;
  let followLatest = true;
  let currentScreen;
  let assetReturn = '#assets';
  let people = [];
  let peopleModal;
  let roomSettings;
  let managementAPI;
  let checkingManagement = false;
  let nextManagementCheck = 0;
  let newSnippetLanguage = '';
  const picker = snippetPicker(snippetName, $('snippet-suggestions'), (selected, previous) => {
    if (!previous) newSnippetLanguage = language.value;
    selectLanguage(language, selected ? selected.lang : newSnippetLanguage);
    updateSubmitLabel();
  });

  function setRoomTitle(name) {
    const title = $('room-title');
    title.textContent = name;
    title.title = name;
  }

  function state(data) {
    setRoomTitle(data.room.title);
    $('room-code').textContent = formatCode(code);
    $('people-count').textContent = data.people.length;
    $('show-people').setAttribute('aria-label', 'Participants: ' + data.people.length);
    if (people.length !== data.people.length || people.some((name, i) => name !== data.people[i])) {
      people = data.people;
      if (peopleModal) renderPeople();
    }
  }

  function renderPeople() {
    const rows = people.map((name) => {
      const row = element('li');
      const dot = element('span', '', 'status-dot');
      dot.setAttribute('aria-hidden', 'true');
      row.append(dot, document.createTextNode(name));
      return row;
    });
    const peopleList = element('ul', '', 'people-list');
    peopleList.append(...rows);
    peopleModal.body.replaceChildren(peopleList);
  }

  function connected(flag) {
    $('connection').classList.toggle('offline', !flag);
    const label = flag ? 'Connected' : 'Reconnecting…';
    $('connection-label').textContent = label;
    $('connection').title = label;
  }

  function openChatAsset(id, version) {
    search.closeAnd(() => assets.openAsset(id, version));
  }

  function moderationPath() {
    return managementAPI ? managementAPI + '/' : base;
  }

  async function setUploadHidden(item, hidden) {
    await request(moderationPath() + 'assets/' + item.asset + '/' + item.num + '/visibility', {
      method: 'POST', data: { hidden },
    });
    refreshSoon();
  }

  async function hideUpload(item) {
    const confirm = await choose('Hide uploaded version?', item.name + ' · v' + item.num,
      [['hide', 'Hide for everyone', 'danger']],
      element('p', 'This version will be hidden from Chat and Assets. You can bring it back from Hidden uploads.', 'muted'));
    if (!confirm) return;
    await setUploadHidden(item, true);
    notify('Upload hidden.');
  }

  async function deleteUpload(item) {
    const confirmed = await choose('Delete ' + item.name + '?',
      item.path ? 'This removes the file from the next folder version. It stays available in earlier versions.'
        : 'This permanently deletes this asset and all its versions.',
      [['delete', item.path ? 'Remove file' : 'Delete permanently', 'danger']]);
    if (!confirmed) return;
    const query = item.path ? '?path=' + encodeURIComponent(item.path) : '';
    const saved = await request(moderationPath() + 'assets/' + item.asset + '/' + item.num + '/delete' + query,
      { method: 'DELETE' });
    refreshSoon();
    notify(item.path ? 'File removed from the folder.' : 'Asset deleted.');
    return saved;
  }

  $('hidden-uploads').addEventListener('click', async () => {
    const modal = present('Hidden uploads');
    await load();

    async function load() {
      modal.error('');
      try {
        const items = await request(moderationPath() + 'hidden-uploads');
        if (!modal.el.open || !modal.body.isConnected) return;
        if (!items.length) {
          modal.body.replaceChildren(element('p', 'No hidden uploads you can restore.', 'muted'));
          return;
        }
        const list = element('ul', '', 'hidden-upload-list');
        for (const item of items) {
          const row = element('li');
          row.append(attachmentLabel(item), button('Show again', async () => {
            await setUploadHidden(item, false);
            await load();
            notify('Upload visible again.');
          }));
          list.append(row);
        }
        modal.body.replaceChildren(list);
      } catch (error) {
        modal.error(error.message);
      }
    }
  });

  function renderAttachment(slot, item) {
    if (item.hidden || item.deleted) {
      slot.replaceChildren(element('span', item.deleted ? 'Attachment deleted' : 'Attachment hidden', 'muted'));
      return;
    }
    const card = button('', () => openChatAsset(item.asset, item.num), 'chat-attachment');
    card.append(assetCover(item.kind, item.name), attachmentLabel(item));
    slot.replaceChildren(card);
  }

  function message(data, context = false) {
    const row = element('li', '', 'message' + (data.mine ? ' is-mine' : ''));
    const content = element('div', '', 'message-content' + (data.kind === 'code' ? ' has-code' : ''));
    const meta = element('div', '', 'msg-meta');
    const bubble = element('div', '', 'bubble');
    const time = element('time', shortTime.format(data.created * 1000));
    time.dateTime = new Date(data.created * 1000).toISOString();
    time.title = dateTime(data.created);
    meta.append(element('strong', data.mine ? 'You' : data.author), time);
    if (!data.mine) {
      const avatar = element('span', Array.from(data.author)[0]?.toUpperCase(), 'avatar');
      avatar.setAttribute('aria-hidden', 'true');
      row.append(avatar);
    }
    if (data.kind === 'code') {
      let heading;
      if (data.asset) {
        heading = button(data.name + ' · v' + data.num,
          () => openChatAsset(data.asset, data.num), 'snippet-heading');
        heading.title = 'Open full version';
      }
      if (data.asset) bubble.dataset.codeAsset = data.asset;
      bubble.append(codeBlock(data.body, data.lang, { heading }));
    } else if (data.kind === 'asset' || data.kind === 'share') {
      if (data.kind === 'share' && data.body.trim()) appendMessageText(bubble, data, context);
      const cards = element('div', '', 'chat-attachments');
      for (const item of data.attachments ?? [{ ...data, kind: data.asset_kind }]) {
        const slot = element('div', '', 'chat-attachment-row');
        slot.dataset.upload = item.asset + ':' + item.num;
        renderAttachment(slot, item);
        cards.append(slot);
      }
      bubble.append(cards);
      if (data.kind === 'asset' && data.body) bubble.append(element('p', data.body, 'msg-text muted attachment-note'));
    } else {
      appendMessageText(bubble, data, context);
    }
    content.append(meta, bubble);
    row.append(content);
    return row;
  }

  function appendMessageText(bubble, data, context) {
    const text = element('div', '', 'msg-text markdown-message');
    const clipped = data.body.split('\n').slice(0, 12).join('\n').slice(0, 900);
    const cutWord = /\S$/.test(clipped) && /\S/.test(data.body.charAt(clipped.length));
    const excerpt = (cutWord ? clipped.replace(/\S+$/, '') : clipped).trimEnd();
    const shortened = excerpt.length < data.body.trimEnd().length;
    const preview = markdownHtml(shortened ? excerpt || '…' : data.body);
    text.innerHTML = preview;
    bubble.append(text);
    if (shortened) {
      text.id = (context ? 'context-message-' : 'message-') + data.id;
      const toggle = button('Show full message', () => {
        const expand = toggle.getAttribute('aria-expanded') === 'false';
        toggle.setAttribute('aria-expanded', String(expand));
        toggle.textContent = expand ? 'Show less' : 'Show full message';
        text.innerHTML = expand ? markdownHtml(data.body) : preview;
      }, 'message-summary');
      toggle.setAttribute('aria-expanded', 'false');
      toggle.setAttribute('aria-controls', text.id);
      bubble.append(toggle);
    }
  }

  function attachmentLabel({ name, kind, size, num }) {
    const label = element('span', '', 'attachment-label');
    const metadata = [{ folder: 'Folder', code: 'Code', file: 'File' }[kind],
      typeof size === 'number' ? formatBytes(size) : '', num ? 'v' + num : ''].filter(Boolean);
    label.append(element('strong', name), element('span', metadata.join(' · '), 'attachment-meta'));
    return label;
  }

  function renderMessages(batch, prepend = false) {
    const fragment = document.createDocumentFragment();
    let day = prepend ? '' : list.lastElementChild?.dataset.day;
    for (const item of batch) {
      const created = shortDay.format(item.created * 1000);
      if (day !== created) {
        fragment.append(element('li', created, 'date-divider'));
        day = created;
      }
      const row = message(item);
      row.id = 'chat-line-' + item.id;
      row.dataset.day = created;
      fragment.append(row);
    }
    if (prepend) {
      if (list.firstElementChild?.textContent === day) list.firstElementChild.remove();
      list.prepend(fragment);
    } else {
      list.append(fragment);
    }
  }

  iconControl(searchButton, 'search', 'Search room');
  searchButton.title = 'Search room (⌘K / Ctrl+K)';
  searchButton.addEventListener('click', search.open);
  $('share-room').prepend(glyph('link'));
  $('leave-room').prepend(glyph('leave'));

  function findChatMessage(id) {
    const row = $('chat-line-' + id);
    if (!row) return;
    return () => {
      location.hash = '#chat';
      showScreen();
      row.tabIndex = -1;
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: 'center' });
    };
  }

  function nearBottom() {
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 100;
  }

  function scrollToLatest() {
    scroller.scrollTop = scroller.scrollHeight;
    latest.hidden = true;
  }

  function placeTabIndicator(tab, slide = false) {
    const target = tab.getBoundingClientRect();
    if (!target.width) return;
    const bounds = nav.getBoundingClientRect();
    if (slide && !tabIndicator.hidden) {
      const current = tabIndicator.getBoundingClientRect();
      const movesRight = target.left + target.right > current.left + current.right;
      tabIndicator.dataset.slide = movesRight ? 'right' : 'left';
    } else {
      delete tabIndicator.dataset.slide;
    }
    tabIndicator.style.left = (target.left - bounds.left) + 'px';
    tabIndicator.style.right = (bounds.right - target.right) + 'px';
    tabIndicator.hidden = false;
  }

  function showScreen() {
    const showAsset = assets.navigate(location.hash);
    const showGallery = showAsset || location.hash === '#assets' || location.hash === '#zasoby';
    const activeLink = location.hash === '#manage' && !manageLink.hidden ? 'manage-link'
      : showGallery ? 'gallery-link' : 'chat-link';
    if (showAsset && currentScreen !== 'asset') assetReturn = currentScreen === 'chat-link' ? '#chat' : '#assets';
    currentScreen = showAsset ? 'asset' : activeLink;
    const showChat = activeLink === 'chat-link';
    if (!showChat && !chat.hidden) {
      savedScroll = scroller.scrollTop;
      followLatest = nearBottom();
    }
    const restorePosition = showChat && chat.hidden;
    chat.hidden = !showChat;
    gallery.hidden = activeLink !== 'gallery-link' || showAsset;
    if (gallery.hidden) galleryAdd.open = false;
    assetScreen.hidden = !showAsset;
    $('asset-toolbar').hidden = !showAsset;
    management.hidden = activeLink !== 'manage-link';
    const previousTab = nav.querySelector('[aria-current]');
    const activeTab = $(activeLink);
    for (const tab of roomTabs) {
      if (tab === activeTab) tab.setAttribute('aria-current', 'page');
      else tab.removeAttribute('aria-current');
    }
    if (previousTab !== activeTab || tabIndicator.hidden) placeTabIndicator(activeTab, true);
    if (restorePosition) {
      if (followLatest) scrollToLatest();
      else scroller.scrollTop = savedScroll;
    }
  }

  function showManagementLink(allowed) {
    if (!allowed) {
      roomSettings = undefined;
      managementAPI = undefined;
    }
    $('room-view').classList.toggle('room-admin', allowed);
    if (manageLink.hidden === !allowed) return;
    manageLink.hidden = !allowed;
    showScreen();
  }

  function applyRoomSettings(room, submitted = {}) {
    if (!roomSettings || settingsName.value === roomSettings.title || settingsName.value === submitted.title) {
      settingsName.value = room.title;
    }
    const current = expiry.draft();
    if (!roomSettings || sameClosure(current, closureDraft(roomSettings)) ||
        (submitted.closure && sameClosure(current, submitted.closure))) expiry.fill(room);
    roomSettings = room;
  }

  async function checkManagement() {
    if (!alive || checkingManagement) return;
    checkingManagement = true;
    nextManagementCheck = Date.now() + 30000;
    const previous = roomSettings;
    try {
      let endpoint = adminRoomAPI(code);
      const room = await request(endpoint).catch((error) => {
        if (error.status !== 401 && error.status !== 404) throw error;
        endpoint = accountRoomAPI(code);
        return request(endpoint);
      });
      if (!alive) return;
      managementAPI = endpoint;
      if (roomSettings === previous) applyRoomSettings(room);
      showManagementLink(true);
    } catch (error) {
      if (alive && (error.status === 401 || error.status === 404)) showManagementLink(false);
    } finally {
      checkingManagement = false;
    }
  }

  function managementError(error) {
    if (error.status !== 401 && error.status !== 404) throw error;
    showManagementLink(false);
    notify(error.message, true);
  }

  formAction($('room-settings-form'), async () => {
    showError($('manage-error'));
    const draft = { title: settingsName.value, closure: expiry.draft() };
    const data = expiry.read(roomSettings);
    if (draft.title.trim() !== roomSettings.title) data.title = draft.title;
    if (!Object.keys(data).length) return notify('No changes to save.');
    try {
      const { room } = await request(managementAPI, { method: 'PATCH', data });
      applyRoomSettings(room, draft);
      setRoomTitle(room.title);
      notify('Room settings saved.');
    } catch (error) {
      managementError(error);
    }
  }, (message) => showError($('manage-error'), message));

  const close = $('manage-close');
  close.addEventListener('click', () => run(close, async () => {
    try {
      const endpoint = managementAPI;
      if (!await closeRoom(code, endpoint)) return;
      alive = false;
      navResize.disconnect();
      clearTimeout(timer);
      location.assign(endpoint.startsWith(accountAPI) ? '/account' : '/admin');
    } catch (error) {
      managementError(error);
    }
  }));

  async function updateChat() {
    const starting = !last;
    let batch;
    do {
      batch = await request(base + 'messages' + (last ? '?after=' + last : ''));
      if (!alive) return;
      if (batch.length) {
        const follow = nearBottom() || starting;
        if (!first) {
          first = batch[0].id;
          older.hidden = batch.length < 80;
        }
        last = batch.at(-1).id;
        $('chat-empty').hidden = true;
        renderMessages(batch);
        if (!chat.hidden && follow) scrollToLatest();
        else latest.hidden = false;
      }
    } while (!starting && batch.length === 80);
  }

  older.addEventListener('click', () => run(older, async () => {
    const batch = await request(base + 'messages?before=' + first);
    const oldHeight = scroller.scrollHeight;
    const oldPosition = scroller.scrollTop;
    if (batch.length) {
      first = batch[0].id;
      renderMessages(batch, true);
    }
    older.hidden = batch.length < 80;
    scroller.scrollTop = oldPosition + scroller.scrollHeight - oldHeight;
  }));
  scroller.addEventListener('scroll', () => {
    if (nearBottom()) latest.hidden = true;
  });
  latest.addEventListener('click', scrollToLatest);

  async function sync(initialState) {
    if (!alive || polling) return;
    polling = true;
    if (initialState || (!document.hidden && Date.now() >= nextManagementCheck)) void checkManagement();
    let nextDelay = document.hidden ? 15000 : 1800;
    try {
      const data = initialState ?? await request(base + 'state');
      if (!alive) return;
      state(data);
      connected(true);
      if (data.last !== last) await updateChat();
      const visibilityChanged = data.room.upload_revision !== uploadRevision;
      if (visibilityChanged) {
        const changes = await request(base + 'upload-visibility?after=' + uploadRevision);
        if (!alive) return;
        for (const item of changes) {
          const selector = item.deleted ? '[data-upload^="' + item.asset + ':"]'
            : '[data-upload="' + item.asset + ':' + item.num + '"]';
          for (const slot of document.querySelectorAll(selector)) {
            renderAttachment(slot, item);
            if (item.deleted) slot.closest('.bubble')?.querySelector('.attachment-note')?.remove();
          }
          if (item.deleted) {
            for (const bubble of document.querySelectorAll('[data-code-asset="' + item.asset + '"]')) {
              renderAttachment(bubble, item);
            }
          }
        }
        assets.refreshVisibility(changes);
      }
      if (data.room.catalog_revision !== catalogRevision || visibilityChanged) {
        const catalog = await request(base + 'catalog');
        if (!alive) return;
        assets.render(catalog);
        picker.update([...catalog.codes, ...catalog.files.filter(({ kind }) => kind === 'file')]);
        catalogRevision = data.room.catalog_revision;
        uploadRevision = data.room.upload_revision;
      }
    } catch (error) {
      if (error.status === 401 || error.status === 404) {
        alive = false;
        navResize.disconnect();
        if ($('dialog').open) $('dialog').close();
        showJoin(code, error.message);
      } else if (alive) {
        connected(false);
        nextDelay = document.hidden ? 15000 : 4500;
      }
    } finally {
      polling = false;
      if (alive) timer = setTimeout(sync, refreshPending ? 0 : nextDelay);
      refreshPending = false;
    }
  }

  function refreshSoon() {
    if (!alive) return;
    if (polling) {
      refreshPending = true;
      return;
    }
    clearTimeout(timer);
    void sync();
  }

  function updateSubmitLabel() {
    const label = mode === 'code' && picker.selected ? 'Save' : 'Send';
    submitMessage.textContent = label;
    submitMessage.title = label + ' (Enter)';
    submitMessage.setAttribute('aria-keyshortcuts', 'Enter');
  }

  function setMode(value, focus = input) {
    mode = value;
    const codeMode = mode === 'code';
    $('code-mode').setAttribute('aria-pressed', String(codeMode));
    $('code-fields').hidden = !codeMode;
    attachMenu.hidden = codeMode;
    input.classList.toggle('code-mode', codeMode);
    updateDraft();
    input.spellcheck = !codeMode;
    if (!codeMode) picker.close();
    updateSubmitLabel();
    focus?.focus();
  }
  iconControl(codeModeControl, 'code', 'Code mode');
  iconControl(attachToggle, 'attach', 'Attach files or folder');
  attachToggle.addEventListener('click', (event) => {
    if (picking || sendingAttachments) event.preventDefault();
  });
  iconControl($('attach-files'), 'file', 'Files', true);
  iconControl($('attach-folder'), 'folder', 'Folder', true);
  iconControl($('hidden-uploads'), 'eyeOff', 'Hidden uploads');
  iconControl(galleryAddToggle, 'plus', 'Add', true);
  iconControl($('pick-file'), 'file', 'Upload files', true);
  iconControl($('pick-folder'), 'folder', 'Upload folder', true);
  iconControl($('add-code'), 'code', 'Add code', true);
  codeModeControl.addEventListener('click', () => setMode(mode === 'code' ? 'text' : 'code'));
  const uploads = uploadPickers($('chat-file-input'), $('chat-folder-input'), acceptAttachments);
  async function acceptAttachments(read) {
    if (picking || sendingAttachments || mode === 'code') return;
    picking = true;
    updateDraft();
    try {
      const selected = await read();
      attachments = limitAttachments([...attachments, ...selected]);
      if (selected.length) input.focus();
    } catch (error) {
      if (error.name !== 'AbortError') notify(error.message, true);
    } finally {
      picking = false;
      updateDraft();
    }
  }

  chat.addEventListener('dragover', (event) => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    const canAttach = mode === 'text' && !picking && !sendingAttachments;
    event.dataTransfer.dropEffect = canAttach ? 'copy' : 'none';
    chat.classList.toggle('attaching-drop', canAttach);
  });
  chat.addEventListener('dragleave', (event) => {
    if (!chat.contains(event.relatedTarget)) chat.classList.remove('attaching-drop');
  });
  chat.addEventListener('drop', (event) => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    chat.classList.remove('attaching-drop');
    if (mode === 'code') {
      notify('Exit code mode to attach files.', true);
      return;
    }
    attachMenu.open = false;
    void acceptAttachments(() => readDrop(event.dataTransfer));
  });
  for (const [id, open] of [['attach-files', uploads.files], ['attach-folder', uploads.folder]]) {
    $(id).addEventListener('click', () => {
      attachMenu.open = false;
      open();
    });
  }
  galleryAdd.addEventListener('click', (event) => {
    const action = event.target.closest('button');
    if (!action || action.disabled) return;
    galleryAdd.open = false;
    galleryAddToggle.focus();
  }, { capture: true });
  const menus = [[attachMenu, attachToggle], [galleryAdd, galleryAddToggle]];
  document.addEventListener('pointerdown', (event) => {
    for (const [menu] of menus) {
      if (menu.open && !menu.contains(event.target)) menu.open = false;
    }
  });
  for (const [menu, toggle] of menus) {
    menu.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || !menu.open) return;
      event.stopPropagation();
      menu.open = false;
      toggle.focus();
    });
  }

  function updateDraft() {
    input.required = !attachments.length;
    input.placeholder = mode === 'code' ? 'Paste or type code…'
      : attachments.length ? 'Add a message…' : 'Write a message…';
    codeModeControl.disabled = Boolean(attachments.length) || picking;
    attachToggle.setAttribute('aria-disabled', String(picking || sendingAttachments));
    pending.hidden = !attachments.length;
    pending.replaceChildren(...attachments.map((packet) => {
      const tile = element('li', '', 'pending-attachment');
      const remove = iconControl(button('', () => {
        attachments = attachments.filter((item) => item !== packet);
        updateDraft();
        input.focus();
      }, 'quiet'), 'close', 'Remove ' + packet.name);
      remove.disabled = sendingAttachments;
      tile.append(assetCover(packet.kind, packet.name),
        attachmentLabel({ ...packet, size: attachmentSize(packet) }), remove);
      return tile;
    }));
  }
  $('add-code').addEventListener('click', () => {
    location.hash = '#chat';
    showScreen();
    if (attachments.length || picking) {
      notify('Send or remove the attachments before switching to code.', true);
      return;
    }
    picker.reset();
    setMode('code', snippetName);
  });
  formAction(form, async () => {
    if (picking) throw new Error('Wait for the folder to finish loading.');
    const sent = input.value;
    const title = snippetName.value;
    const target = picker.selected;
    const kind = mode;
    const data = { kind, body: sent };
    if (kind === 'code') {
      data.lang = language.value;
      const existing = target ?? picker.fileNamed(title);
      if (existing?.kind === 'file') {
        const choice = await choose('A file already uses this name', existing.name,
          [['version', 'Replace with code', 'primary'], ['copy', 'Save as copy', '']]);
        if (!choice) return;
        if (choice === 'version') {
          data.asset = existing.id;
          data.version = existing.num;
        } else {
          data.title = existing.name;
        }
      } else if (existing) {
        data.asset = existing.id;
        data.version = existing.num;
      } else {
        data.title = title;
      }
    }
    if (attachments.length) {
      sendingAttachments = true;
      updateDraft();
      uploadProgress.value = 0;
      try {
        const resolved = await resolveShareConflicts(base, attachments);
        if (!resolved) return;
        uploadProgress.hidden = false;
        await shareAttachments(base, sent, resolved, (percent) => { uploadProgress.value = percent; });
        attachments = [];
      } finally {
        uploadProgress.hidden = true;
        sendingAttachments = false;
        updateDraft();
      }
    } else {
      await request(base + 'messages', { method: 'POST', data });
    }
    if (input.value === sent) {
      input.value = '';
      if (kind === 'code' && picker.selected === target && snippetName.value === title) {
        picker.reset();
        if (mode === 'code') setMode('text', null);
      }
    }
    if (!chat.hidden) input.focus();
    scrollToLatest();
    refreshSoon();
  });
  $('show-people').addEventListener('click', () => {
    peopleModal = present('Participants');
    renderPeople();
    peopleModal.el.addEventListener('close', () => { peopleModal = null; }, { once: true });
  });
  $('share-room').addEventListener('click', () => showRoomInvite(code));
  $('leave-room').addEventListener('click', () => run($('leave-room'), async () => {
    await request(base + 'leave', { method: 'POST' });
    alive = false;
    navResize.disconnect();
    clearTimeout(timer);
    location.assign('/');
  }));
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      void checkManagement();
      refreshSoon();
    }
  });
  window.addEventListener('hashchange', () => {
    showScreen();
    if (location.hash === '#manage') void checkManagement();
  });
  window.addEventListener('keydown', (event) => {
    if (!alive || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    const dialogOpen = $('dialog').open;
    const key = event.key.toLowerCase();
    const command = event.ctrlKey !== event.metaKey && !event.altKey && !event.shiftKey;
    if (command && key === 'k' && (!dialogOpen || search.active)) {
      event.preventDefault();
      if (!event.repeat) search.open();
      return;
    }
    if (dialogOpen) return;

    if (command && !assetScreen.hidden && (key === 's' || key === 'enter') && assets.saveEdit()) {
      event.preventDefault();
      return;
    }
    if (key === 'enter' && event.target === input && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      if (!event.repeat && !submitMessage.disabled) form.requestSubmit();
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    if (key === 'escape' && !assetScreen.hidden) {
      event.preventDefault();
      if (!assets.finishEditing()) location.hash = assetReturn;
      return;
    }
    if (key === '/' && !event.target.closest?.('input, textarea, select, [contenteditable]')) {
      event.preventDefault();
      if (!event.repeat) search.open();
    }
  });
  assets.render();
  void sync(initial);
  showScreen();
  navResize.observe(nav);
  for (const tab of roomTabs) navResize.observe(tab);
}

async function closeRoom(code, endpoint = adminRoomAPI(code)) {
  const confirmed = await choose('Close room ' + formatCode(code) + '?',
    'Closing the room immediately deletes its messages, code, files, folders, and version history.',
    [['close', 'Close and delete data', 'danger']]);
  if (!confirmed) return false;
  await request(endpoint, { method: 'DELETE' });
  return true;
}

let adminTimer;

function roomCard(room, roomEndpoint = adminRoomAPI, refresh = loadRooms) {
  const item = element('article', '', 'admin-room');
  const code = element('span', formatCode(room.code), 'mono room-id');
  const title = element('h3', room.title);
  const detail = element('p', '', 'muted');
  detail.append(code, ' · Online: ' + room.online);
  if (room.close_at != null) detail.append(' · Closes: ' + dateTime(room.close_at));
  else {
    detail.append(' · Retention: ' + room.hours + ' hours');
    if (!room.online) detail.append(' · Expires: ' + dateTime(room.expires));
  }
  const actions = element('div', '', 'small-actions');
  actions.append(
    link('Open', roomLink(room.code)),
    button('Invite', () => showRoomInvite(room.code)),
    button('Edit auto-close', () => changeClosure(room, roomEndpoint(room.code), refresh)),
    button('Close', async () => {
      if (!await closeRoom(room.code, roomEndpoint(room.code))) return;
      await refresh();
      notify('Room closed.');
    }, 'danger'),
  );
  item.append(title, detail, actions);
  return item;
}

function changeClosure(room, endpoint, refresh) {
  const modal = present('Room auto-close');
  const form = element('form', '', 'dialog-form');
  const expiry = closureFields('retention');
  expiry.fill(room);
  const submit = element('button', 'Save', 'primary');
  submit.type = 'submit';
  form.append(expiry.node, submit);
  modal.body.append(form);
  formAction(form, async () => {
    const data = expiry.read(room);
    if (Object.keys(data).length) await request(endpoint, { method: 'PATCH', data });
    modal.el.close();
    await refresh();
    notify('Auto-close settings saved.');
  }, modal.error);
}

let displayedRooms;

async function loadRooms() {
  const rooms = await request(adminAPI + 'rooms');
  const snapshot = JSON.stringify(rooms.map((room) => ({ ...room, expires: room.online && room.close_at == null ? 0 : room.expires })));
  if (snapshot === displayedRooms) return;
  displayedRooms = snapshot;
  $('room-count').textContent = rooms.length;
  const content = rooms.length ? rooms.map((room) => roomCard(room)) : [element('p', 'No active rooms.', 'empty')];
  $('active-rooms').replaceChildren(...content);
}

async function adminScreen() {
  clearInterval(adminTimer);
  try {
    await loadRooms();
    view('admin-view');
    adminTimer = setInterval(() => loadRooms().catch((error) => {
      if (error.status === 401) {
        clearInterval(adminTimer);
        view('login-view');
        showError($('login-error'), error.message);
      }
    }), 5000);
  } catch (error) {
    view('login-view');
    if (error.status !== 401) showError($('login-error'), error.message);
  }
}

formAction($('login-form'), async () => {
  showError($('login-error'));
  await request(adminAPI + 'login', { method: 'POST', data: { password: $('password').value } });
  $('login-form').reset();
  await adminScreen();
}, (message) => showError($('login-error'), message));

$('admin-logout').addEventListener('click', () => run($('admin-logout'), async () => {
  await request(adminAPI + 'logout', { method: 'POST' });
  clearInterval(adminTimer);
  view('login-view');
}));

const newExpiry = closureFields('new');
$('new-expiry').append(newExpiry.node);
formAction($('create-form'), async () => {
  const data = { title: $('new-title').value, ...newExpiry.read() };
  const room = await request(adminAPI + 'rooms', { method: 'POST', data });
  $('create-form').reset();
  newExpiry.fill({ hours: 24, close_at: null });
  await loadRooms();
  showRoomInvite(room.code, true);
});

function showInvite(title, { label, address, description, expires, next, returnFocus }) {
  const modal = present(title);
  modal.body.className = 'invite-dialog';
  const fieldLabel = element('label', label);
  fieldLabel.htmlFor = 'invite-address';
  const input = element('input');
  input.id = fieldLabel.htmlFor;
  input.value = address;
  input.readOnly = true;
  input.spellcheck = false;
  const row = element('div', '', 'invite-link-row');
  const copy = element('button', '', 'invite-copy submit-progress' + (next ? '' : ' primary'));
  copy.type = 'button';
  const labelText = element('span', 'Copy link');
  const symbol = element('span', '', 'invite-copy-icon');
  const check = glyph('check');
  check.firstElementChild.setAttribute('pathLength', '1');
  symbol.append(glyph('copy'), check);
  copy.append(symbol, labelText);
  row.append(input, copy);
  const field = element('div', '', 'invite-field');
  field.append(fieldLabel, row);
  const status = element('p', '', 'sr-only');
  status.role = 'status';
  modal.body.append(element('p', description, 'invite-description'), field, status);
  if (expires) {
    const time = element('time', dateTime(expires));
    time.dateTime = new Date(expires * 1000).toISOString();
    const details = element('p', '', 'invite-expiry');
    details.append('Single use · Expires ', time);
    modal.body.append(details);
  }
  if (next) modal.body.append(next);
  const isCurrent = () => modal.el.open && modal.body.isConnected;
  copy.addEventListener('click', async () => {
    if (copy.hasAttribute('aria-busy')) return;
    copy.setAttribute('aria-busy', 'true');
    modal.error('');
    try {
      await navigator.clipboard.writeText(address);
      if (!isCurrent()) return;
      copy.dataset.copied = '';
      labelText.textContent = 'Copied';
      status.textContent = 'Invite link copied.';
    } catch {
      if (!isCurrent()) return;
      delete copy.dataset.copied;
      labelText.textContent = 'Copy link';
      status.textContent = '';
      modal.error('Automatic copying is unavailable. Copy the selected link.');
      input.focus();
      input.select();
    } finally {
      copy.removeAttribute('aria-busy');
    }
  });
  if (returnFocus) modal.el.addEventListener('close', () => {
    if (!modal.el.open) returnFocus()?.focus();
  }, { once: true });
  copy.focus();
}

function showRoomInvite(code, created = false) {
  showInvite(created ? 'Room created' : 'Invite to room', {
    label: 'Room invite link',
    address: fullLink(code),
    description: 'Share the link or give guests the room code ' + formatCode(code) + '.',
    next: created ? link('Open room', roomLink(code), 'button primary invite-next') : null,
  });
}

function showAccountInvite(invite, returnFocus) {
  const address = new URL('/account', location.origin);
  address.hash = 'invite=' + invite.invite;
  showInvite('Account invitation', {
    label: 'Account invite link',
    address: address.href,
    description: 'Share this link so the recipient can set their password.',
    expires: invite.expires,
    returnFocus,
  });
}

function showPasswordReset(reset, returnFocus) {
  const address = new URL('/account', location.origin);
  address.hash = 'reset=' + reset.reset;
  showInvite('Password reset link', {
    label: 'Password reset link',
    address: address.href,
    description: 'Share this link with the account holder. Setting a new password signs out all existing account sessions.',
    expires: reset.expires,
    returnFocus,
  });
}

async function loadAccounts() {
  const accounts = await request(adminAPI + 'users');
  const cards = accounts.map((account) => {
    const card = element('article', '', 'admin-room');
    const detail = element('p', '', 'muted');
    const status = account.disabled ? 'Suspended' : account.active ? 'Active'
      : account.invite_expires * 1000 > Date.now() ? 'Invited' : 'Needs invitation';
    detail.textContent = status + ' · ' + account.rooms + ' / ' + account.room_limit + ' active rooms';
    const manage = button('Manage', () => editAccount(account));
    manage.id = 'manage-user-' + account.id;
    manage.setAttribute('aria-label', 'Manage ' + account.username);
    card.append(element('h3', account.username), detail, manage);
    return card;
  });
  $('account-list').replaceChildren(...(cards.length ? cards : [element('p', 'No users yet.', 'empty')]));
}

function editAccount(account) {
  const endpoint = adminAPI + 'users/' + account.id;
  const returnFocus = () => $('manage-user-' + account.id);
  const modal = present('Manage ' + account.username);
  const form = element('form', '', 'dialog-form');
  const nameLabel = element('label', 'Username');
  const name = element('input');
  name.id = 'edit-account-username';
  nameLabel.htmlFor = name.id;
  name.required = true;
  name.minLength = 3;
  name.maxLength = 32;
  name.value = account.username;
  const label = element('label', 'Active room limit');
  const limit = element('input');
  limit.type = 'number';
  limit.min = 0;
  limit.max = 100;
  limit.required = true;
  limit.value = account.room_limit;
  limit.id = 'edit-account-limit';
  label.htmlFor = limit.id;
  const suspend = element('input');
  suspend.type = 'checkbox';
  suspend.checked = Boolean(account.disabled);
  const access = element('label', '', 'account-access');
  access.append(suspend, 'Suspend account');
  const save = element('button', 'Save', 'primary');
  save.type = 'submit';
  form.append(nameLabel, name, label, limit, access, save);
  const actions = element('div', '', 'small-actions account-actions');
  if (!account.disabled) {
    if (account.active) actions.append(button('Reset password', async () => {
      const reset = await request(endpoint + '/reset-password', { method: 'POST' });
      if (modal.el.open && modal.body.isConnected) showPasswordReset(reset, returnFocus);
    }));
    else actions.append(button('New invite link', async () => {
      const invite = await request(endpoint + '/invite', { method: 'POST' });
      if (modal.el.open && modal.body.isConnected) showAccountInvite(invite, returnFocus);
      await loadAccounts();
    }));
  }
  actions.append(button('Delete user', async () => {
    const confirmed = await choose('Delete ' + account.username + '?',
      'The account and its sessions will be removed. Its rooms will stay open under the main administrator.',
      [['delete', 'Delete user', 'danger']]);
    if (!confirmed) {
      editAccount(account);
      return;
    }
    await request(endpoint, { method: 'DELETE' });
    await loadAccounts();
    ($('account-list').querySelector('button') ?? $('invite-username')).focus();
    notify('User deleted.');
  }, 'danger'));
  modal.body.append(form, actions);
  name.focus();
  formAction(form, async () => {
    await request(endpoint, { method: 'PATCH', data: {
      username: name.value, room_limit: limit.valueAsNumber, disabled: suspend.checked,
    } });
    modal.el.close();
    await loadAccounts();
    returnFocus()?.focus();
    notify('Account updated.');
  }, modal.error);
}

for (const tab of ['rooms', 'users']) {
  $('admin-' + tab + '-tab').addEventListener('click', () => run($('admin-' + tab + '-tab'), async () => {
    for (const key of ['rooms', 'users']) {
      $('admin-' + key + '-tab').setAttribute('aria-pressed', String(tab === key));
      $('admin-' + key + '-panel').hidden = tab !== key;
    }
    if (tab === 'users') await loadAccounts();
  }));
}

formAction($('invite-form'), async () => {
  const signup = await request(adminAPI + 'users', { method: 'POST', data: {
    username: $('invite-username').value,
    room_limit: $('invite-limit').valueAsNumber,
  } });
  $('invite-form').reset();
  showAccountInvite(signup, () => $('invite-username'));
  await loadAccounts();
});

const accountParams = new URLSearchParams(location.pathname === '/account' ? location.hash.slice(1) : '');
let accountLink = accountParams.has('reset') ? { action: 'reset-password', key: 'reset', token: accountParams.get('reset') }
  : accountParams.has('invite') ? { action: 'claim', key: 'invite', token: accountParams.get('invite') } : null;
const accountExpiry = closureFields('owned');
$('owned-expiry').append(accountExpiry.node);

function showAccountLogin(message = '') {
  const settingPassword = Boolean(accountLink);
  const resetting = accountLink?.action === 'reset-password';
  view('account-login-view');
  $('account-login-title').textContent = resetting ? 'Set a new password' : settingPassword ? 'Activate your account' : 'Log in';
  $('account-login-submit').textContent = resetting ? 'Save password' : settingPassword ? 'Activate account' : 'Log in';
  $('account-username-field').hidden = settingPassword;
  $('account-username').required = !settingPassword;
  $('account-password').autocomplete = settingPassword ? 'new-password' : 'current-password';
  $('account-password').minLength = settingPassword ? 12 : 1;
  $('account-password-hint').hidden = !settingPassword;
  $('account-confirm-field').hidden = !resetting;
  $('account-confirm-password').required = resetting;
  showError($('account-login-error'), message);
}

async function loadOwnedRooms() {
  const account = await request(accountAPI + 'rooms');
  $('account-room-limit').textContent = account.rooms.length + ' of ' + account.room_limit + ' active rooms';
  const cards = account.rooms.map((room) => roomCard(room, accountRoomAPI, loadOwnedRooms));
  $('owned-rooms').replaceChildren(...(cards.length ? cards : [element('p', 'No active rooms.', 'empty')]));
  view('account-view');
}

formAction($('account-login-form'), async () => {
  showError($('account-login-error'));
  const action = accountLink?.action ?? 'login';
  const data = { password: $('account-password').value };
  if (accountLink) data[accountLink.key] = accountLink.token;
  else data.username = $('account-username').value;
  if (action === 'reset-password') data.confirm_password = $('account-confirm-password').value;
  await request(accountAPI + action, { method: 'POST', data });
  $('account-login-form').reset();
  if (accountLink) {
    accountLink = null;
    history.replaceState(null, '', '/account');
  }
  if (action === 'reset-password') {
    showAccountLogin();
    $('account-username').focus();
    notify('Password updated. Log in with your new password.');
    return;
  }
  await loadOwnedRooms();
}, (message) => showError($('account-login-error'), message));

$('account-logout').addEventListener('click', () => run($('account-logout'), async () => {
  await request(accountAPI + 'logout', { method: 'POST' });
  showAccountLogin();
}));

formAction($('account-create-form'), async () => {
  const room = await request(accountAPI + 'rooms', { method: 'POST', data: {
    title: $('owned-title-input').value, ...accountExpiry.read(),
  } });
  $('account-create-form').reset();
  accountExpiry.fill({ hours: 24, close_at: null });
  showRoomInvite(room.code, true);
  await loadOwnedRooms();
});

async function start() {
  if (location.pathname === '/admin') {
    await adminScreen();
    return;
  }
  if (location.pathname === '/account') {
    if (accountLink) showAccountLogin();
    else {
      try {
        await loadOwnedRooms();
      } catch (error) {
        showAccountLogin(error.status === 401 ? '' : error.message);
      }
    }
    return;
  }
  const room = /^\/r\/([0-9]{6})$/.exec(location.pathname);
  if (!room) {
    showJoin();
    showRecentRooms();
    return;
  }
  const code = room[1];
  try {
    await activateRoom(code, await request(roomAPI(code) + 'state'));
  } catch (error) {
    showJoin(code, error.status === 401 ? '' : error.message);
  }
}

void start();
