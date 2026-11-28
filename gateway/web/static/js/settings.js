// Settings dialog, shared by every page (the gear in the top bar).
//
// Settings live in collapsible groups (<details>, open state remembered per
// browser). "Node names" edits the gateway's alias table: the name each
// node's readings are published under (dashboard, live view, history), while
// commands keep using its radio id. The whole table is saved at once, so two
// nodes can swap names. History stored under a node's older name gets a
// Rename button that moves it to the current name.
//
// Text from the radio (node ids) is only ever inserted as text (h()).

import { ApiError, api, fmtDur, freshness, h, icon, Poller, prefs, setAge, toast } from './common.js';

const POLL_MS = 10000;
const SEARCH_MIN = 7; // show the filter once there are this many nodes
const DEFAULT_MAX_LEN = 32;
// The gateway's rule (gateway/aliases.py): letters, digits, space, - and _,
// starting and ending with a letter or digit
const NAME_RE = /^[A-Za-z0-9](?:[A-Za-z0-9 _-]*[A-Za-z0-9])?$/;

/** Like the gateway: trim and collapse runs of whitespace. */
const cleanName = (v) => v.split(/\s+/).filter(Boolean).join(' ');
/** What a name contributes to series ids; equal keys collide. */
const nameKey = (n) => n.toLowerCase().replace(/[ -]/g, '_');
const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const S = {
  dlg: null,
  data: null, // last GET /api/aliases
  rows: new Map(), // radio id -> row (see buildRow)
  loaded: false,
  query: '',
  saving: false,
  renaming: null, // `${radio}\n${old name}` while a rename runs
  serverErrors: new Map(), // radio id -> message from the last refused save
  focusNode: null,
  gen: 0, // bumped by saves/renames/close: older poll responses are dropped
  onChange: () => {},
  poller: null,
  el: {},
};

// ---------------------------------------------------------------------------
// Rows
// ---------------------------------------------------------------------------

/** The alias a row would save ('' = use the radio id). */
function effective(r) {
  const name = cleanName(r.draft);
  return name === r.id ? '' : name;
}

const isDirty = (r) => effective(r) !== (r.node.alias ?? '');

function buildRow(node) {
  const r = { id: node.id, node, draft: node.alias ?? '', histKey: null, renames: [] };
  const hintId = `alias-hint-${S.rows.size}`;
  r.input = h('input', {
    class: 'input',
    type: 'text',
    value: r.draft,
    placeholder: node.id,
    maxlength: String(S.data?.max_len ?? DEFAULT_MAX_LEN),
    autocomplete: 'off',
    autocapitalize: 'words',
    spellcheck: 'false',
    enterkeyhint: 'done',
    'aria-label': `Name for ${node.id}`,
    'aria-describedby': hintId,
    oninput: () => {
      r.draft = r.input.value;
      S.serverErrors.delete(r.id);
      refresh();
    },
    onkeydown: (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        save();
      } else if (e.key === 'Escape' && isDirty(r)) {
        // First Escape undoes this row's edit; the next one closes
        e.preventDefault();
        e.stopPropagation();
        r.draft = r.node.alias ?? '';
        r.input.value = r.draft;
        refresh();
      }
    },
  });
  r.clear = h(
    'button',
    {
      type: 'button',
      class: 'alias-clear',
      title: 'Use the radio id',
      'aria-label': `Clear the name of ${node.id}`,
      onclick: () => {
        r.draft = '';
        r.input.value = '';
        S.serverErrors.delete(r.id);
        refresh();
        r.input.focus();
      },
    },
    icon('x'),
  );
  r.dot = h('span', { class: 'alias-dot' });
  r.meta = h('span', { class: 'alias-meta' });
  r.hint = h('div', { class: 'alias-hint', id: hintId, 'aria-live': 'polite' });
  r.history = h('div', { class: 'alias-histories' });
  r.el = h(
    'div',
    { class: 'alias-row', role: 'listitem', 'data-node': node.id },
    h(
      'div',
      { class: 'alias-node' },
      h(
        'div',
        { class: 'alias-id' },
        r.dot,
        h('span', { class: 'alias-radio', title: 'Radio id' }, node.id),
        node.local ? h('span', { class: 'badge badge-outline' }, 'gateway') : null,
      ),
      r.meta,
    ),
    h('div', { class: 'alias-field' }, h('div', { class: 'alias-input' }, r.input, r.clear), r.hint),
    r.history,
  );
  return r;
}

function updateRow(r, node, resetDraft) {
  const wasDirty = isDirty(r);
  r.node = node;
  // Pick up a name saved elsewhere, but never clobber an edit in progress
  if (resetDraft || (!wasDirty && document.activeElement !== r.input)) {
    r.draft = node.alias ?? '';
    if (r.input.value !== r.draft) r.input.value = r.draft;
  }
  if (node.live) {
    const [level, label] = freshness(node);
    r.dot.className = `alias-dot ${level}`;
    r.dot.title = label;
    setAge(r.meta, node.age_s, 'heard ');
  } else {
    r.dot.className = 'alias-dot off';
    r.dot.title = 'Not heard since the gateway started';
    delete r.meta.dataset.ageBase;
    r.meta.textContent = 'not heard since the gateway started';
  }
  renderHistory(r);
}

function day(ts) {
  const d = new Date(ts * 1000);
  const opts = { month: 'short', day: 'numeric' };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
  return d.toLocaleDateString([], opts);
}

function historySpan(g) {
  const recent = (S.data?.now ?? Date.now() / 1000) - g.last_ts < 3600;
  const start = day(g.first_ts);
  const end = recent ? 'now' : day(g.last_ts);
  const span = g.last_ts - g.first_ts;
  const range = start === end ? start : `${start} – ${end}`;
  return span >= 60 ? `${range} · ${fmtDur(span)} of samples` : range;
}

/** Callouts for history still stored under older names (rebuilt only when it changes). */
function renderHistory(r) {
  const groups = S.data?.history ? r.node.history || [] : [];
  const key = JSON.stringify([r.node.name, groups]);
  if (key === r.histKey) return;
  r.histKey = key;
  r.renames = [];
  r.history.replaceChildren(
    ...groups.map((g) => {
      const btn = g.blocked ? null : h('button', { type: 'button', class: 'btn btn-sm alias-rename', onclick: () => rename(r, g) });
      if (btn) r.renames.push({ btn, g });
      return h(
        'div',
        { class: `alias-history${g.blocked ? ' blocked' : ''}` },
        h('span', { class: 'alias-history-icon' }, icon(g.blocked ? 'alert' : 'database')),
        h(
          'div',
          { class: 'alias-history-text' },
          h(
            'div',
            null,
            h('b', null, `${g.series} series`),
            ' in history still named ',
            h('span', { class: 'alias-old' }, g.name),
          ),
          h('div', { class: 'alias-history-sub' }, g.blocked ? `${g.blocked}. Clear it in Storage to rename.` : historySpan(g)),
        ),
        btn,
      );
    }),
  );
  r.history.hidden = !groups.length;
}

// ---------------------------------------------------------------------------
// Validation (mirrors the gateway, which has the final say)
// ---------------------------------------------------------------------------

function findErrors() {
  const out = new Map();
  const maxLen = S.data?.max_len ?? DEFAULT_MAX_LEN;
  const owners = new Map(); // name key -> rows publishing under it
  for (const r of S.rows.values()) {
    const name = cleanName(r.draft);
    if (name.length > maxLen) out.set(r.id, `At most ${maxLen} characters`);
    else if (name && !NAME_RE.test(name)) {
      out.set(r.id, 'Use letters, numbers, spaces, - or _, starting and ending with a letter or number');
    }
    const key = nameKey(effective(r) || r.id);
    if (!owners.has(key)) owners.set(key, []);
    owners.get(key).push(r);
  }
  for (const rows of owners.values()) {
    if (rows.length < 2) continue;
    // Blame the edit that caused the clash, not a saved name it ran into
    const edited = rows.some(isDirty);
    for (const r of rows) {
      if (out.has(r.id) || !effective(r) || (edited && !isDirty(r))) continue; // a plain radio id isn't at fault
      const other = rows.find((x) => x !== r);
      out.set(r.id, effective(other) ? `${other.id} already has this name` : `This is the radio id of ${other.id}`);
    }
  }
  for (const [id, msg] of S.serverErrors) if (!out.has(id)) out.set(id, msg);
  return out;
}

// ---------------------------------------------------------------------------
// Painting
// ---------------------------------------------------------------------------

function paintHint(r, err, dirty) {
  let parts = null;
  if (err) parts = [h('span', { class: 'alias-error' }, icon('alert'), err)];
  else if (dirty) {
    const name = effective(r);
    parts = name
      ? ['Series ids will start with ', h('span', { class: 'mono' }, `${nameKey(name)}_`)]
      : ['Back to its radio id: ids start with ', h('span', { class: 'mono' }, `${nameKey(r.id)}_`)];
  }
  r.hint.replaceChildren(...(parts || []));
  r.hint.hidden = !parts;
}

function refresh() {
  const errs = findErrors();
  let dirty = 0;
  for (const r of S.rows.values()) {
    const err = errs.get(r.id) || null;
    const d = isDirty(r);
    if (d) dirty++;
    r.el.classList.toggle('dirty', d);
    r.el.classList.toggle('invalid', !!err);
    r.input.classList.toggle('dirty', d && !err);
    r.input.setAttribute('aria-invalid', String(!!err));
    r.clear.hidden = !r.draft;
    paintHint(r, err, d);
    for (const { btn, g } of r.renames) {
      const busy = S.renaming === `${r.id}\n${g.name}`;
      btn.disabled = S.saving || !!S.renaming || d;
      btn.title = d ? 'Save the new name first' : `Move this history to “${r.node.name}”`;
      btn.classList.toggle('busy', busy);
      btn.replaceChildren(busy ? h('span', { class: 'spinner' }) : icon('arrow'), busy ? 'Renaming…' : `Rename to ${r.node.name}`);
    }
  }
  S.dirty = dirty;

  const { saveBtn, closeBtn, status } = S.el;
  saveBtn.disabled = S.saving || !dirty || errs.size > 0;
  // (replaceChildren would print a null as text)
  saveBtn.replaceChildren(
    ...(S.saving ? [h('span', { class: 'spinner' }), 'Saving…'] : [dirty > 1 ? `Save ${dirty} names` : 'Save']),
  );
  closeBtn.textContent = dirty ? 'Cancel' : 'Close';
  status.classList.toggle('error', errs.size > 0);
  status.textContent = errs.size
    ? errs.size === 1 ? 'One name needs fixing' : `${errs.size} names need fixing`
    : dirty ? `${dirty} unsaved change${dirty === 1 ? '' : 's'}` : '';

  paintSummary();
}

function paintSummary() {
  const d = S.data;
  const { groupSub, groupBadge } = S.el;
  if (!d) {
    groupSub.textContent = 'Friendly names for the dashboard, live view and history';
    groupBadge.hidden = true;
    return;
  }
  const named = Object.keys(d.aliases || {}).length;
  const total = d.nodes.length;
  groupSub.textContent = total
    ? `${named ? `${named} of ${total}` : `None of ${total}`} node${total === 1 ? '' : 's'} named`
    : 'No nodes heard yet';
  const stale = d.history ? d.nodes.reduce((n, x) => n + (x.history || []).filter((g) => !g.blocked).length, 0) : 0;
  groupBadge.hidden = !stale;
  groupBadge.textContent = `${stale} to rename`;
  groupBadge.title = 'History still stored under an older name';
}

function applyFilter() {
  const q = S.query;
  let shown = 0;
  for (const r of S.rows.values()) {
    // Saved names only: typing a new name must not hide the row being edited
    const hit = !q || r.id.toLowerCase().includes(q) || (r.node.alias || '').toLowerCase().includes(q);
    r.el.hidden = !hit;
    if (hit) shown++;
  }
  const { empty } = S.el;
  empty.hidden = !S.loaded || shown > 0;
  empty.textContent = S.rows.size ? 'No nodes match the filter.' : 'No nodes yet. They appear here once the gateway hears them.';
}

// ---------------------------------------------------------------------------
// Data
// ---------------------------------------------------------------------------

function applyData(data, { resetDrafts = false } = {}) {
  const first = !S.loaded;
  S.data = data;
  S.loaded = true;
  if (first) S.el.list.replaceChildren();
  const seen = new Set();
  for (const node of data.nodes) {
    seen.add(node.id);
    let r = S.rows.get(node.id);
    if (!r) {
      r = buildRow(node);
      S.rows.set(node.id, r);
      S.el.list.append(r.el);
    }
    updateRow(r, node, resetDrafts);
  }
  for (const [id, r] of S.rows) {
    if (!seen.has(id) && !isDirty(r)) {
      r.el.remove();
      S.rows.delete(id);
    }
  }
  S.el.searchWrap.hidden = S.rows.size < SEARCH_MIN && !S.query;
  S.el.note.textContent =
    `Up to ${data.max_len ?? DEFAULT_MAX_LEN} letters, numbers, spaces, - or _. A new name applies to new readings at once ` +
    'and charts follow it. History already stored keeps its old name until you rename it.';
  refresh();
  applyFilter();
  if (first && S.focusNode) focusRow(S.focusNode);
}

async function load() {
  const gen = S.gen;
  try {
    const data = await api('/api/aliases');
    if (gen !== S.gen || !S.dlg.open) return; // superseded by a save, or closed
    applyData(data);
  } catch (e) {
    if (!S.loaded && gen === S.gen) {
      S.el.list.replaceChildren(
        h(
          'div',
          { class: 'alias-empty alias-failed' },
          h('span', null, `Could not load nodes: ${e.message}`),
          h('button', { type: 'button', class: 'btn btn-sm', onclick: () => S.poller.now() }, 'Retry'),
        ),
      );
    }
    throw e; // the poller backs off
  }
}

function flash(r, cls) {
  r.el.classList.remove(cls);
  void r.el.offsetWidth; // restart the animation
  r.el.classList.add(cls);
  setTimeout(() => r.el.classList.remove(cls), 1700);
}

async function save() {
  if (S.saving || !S.dirty) return;
  const errs = findErrors();
  if (errs.size) {
    const first = [...S.rows.values()].find((r) => errs.has(r.id));
    first?.input.focus();
    return;
  }
  const table = {};
  for (const r of S.rows.values()) {
    const name = effective(r);
    if (name) table[r.id] = name;
  }
  const changedRows = [...S.rows.values()].filter(isDirty);
  S.saving = true;
  S.gen++;
  refresh();
  try {
    const res = await api('/api/aliases', { method: 'PUT', body: { aliases: table } });
    S.serverErrors.clear();
    S.gen++;
    S.saving = false;
    applyData(res, { resetDrafts: true });
    for (const r of changedRows) if (S.rows.has(r.id)) flash(r, 'saved');
    const changed = res.changed || [];
    if (changed.length === 1) {
      const c = changed[0];
      toast(c.to === c.id ? `${c.id} uses its radio id again` : `${c.id} is now “${c.to}”`);
    } else if (changed.length) {
      toast(`Saved ${changed.length} names`);
    }
    if (changed.length && !res.persisted) {
      toast('Applied, but not saved to the gateway config file: the names reset when it restarts', 'error', 7000);
    }
    if (changed.length) S.onChange({ names: changed });
  } catch (e) {
    S.saving = false;
    if (e instanceof ApiError && e.body?.node && S.rows.has(e.body.node)) {
      S.serverErrors.set(e.body.node, e.message);
      refresh();
      S.rows.get(e.body.node).input.focus();
    } else {
      toast(`Could not save names: ${e.message}`, 'error');
    }
  } finally {
    S.saving = false;
    refresh();
  }
}

async function rename(r, g) {
  if (S.renaming || S.saving || isDirty(r)) return;
  S.renaming = `${r.id}\n${g.name}`;
  S.gen++;
  refresh();
  try {
    const res = await api('/api/aliases/rename', { method: 'POST', body: { node: r.id, from: g.name } });
    S.gen++;
    S.renaming = null;
    applyData(res);
    if (S.rows.has(r.id)) flash(r, 'saved');
    if (res.series) {
      const merged = res.merged ? `, merged with ${res.merged} recorded since` : '';
      toast(`Renamed ${res.series} series to “${res.to}”${merged}`);
      S.onChange({ history: r.id });
    } else {
      toast('Nothing left to rename');
    }
  } catch (e) {
    toast(`Could not rename history: ${e.message}`, 'error', 6000);
  } finally {
    S.renaming = null;
    refresh();
  }
}

// ---------------------------------------------------------------------------
// Dialog
// ---------------------------------------------------------------------------

function focusRow(id) {
  const r = S.rows.get(id);
  S.focusNode = null;
  if (!r) return;
  S.el.group.open = true;
  if (r.el.hidden) {
    S.query = '';
    S.el.search.value = '';
    applyFilter();
  }
  requestAnimationFrame(() => {
    r.el.scrollIntoView({ block: 'center', behavior: reducedMotion() ? 'auto' : 'smooth' });
    r.input.focus({ preventScroll: true });
    r.input.select();
    flash(r, 'flash');
  });
}

function confirmDiscard() {
  return !S.dirty || confirm('Discard your unsaved name changes?');
}

function requestClose() {
  if (confirmDiscard()) S.dlg.close();
}

function onClosed() {
  S.poller.stop();
  S.gen++;
  S.rows.clear();
  S.serverErrors.clear();
  S.loaded = false;
  S.data = null;
  S.dirty = 0;
  S.query = '';
  S.el.search.value = '';
  S.el.list.replaceChildren();
}

function buildDialog() {
  const el = S.el;
  el.closeBtn = h('button', { class: 'btn', type: 'button', onclick: requestClose }, 'Close');
  el.saveBtn = h('button', { class: 'btn btn-primary', type: 'button', disabled: true, onclick: save }, 'Save');
  el.status = h('div', { class: 'settings-status', 'aria-live': 'polite' });
  el.search = h('input', {
    class: 'input',
    type: 'search',
    placeholder: 'Filter by radio id or name',
    autocomplete: 'off',
    spellcheck: 'false',
    'aria-label': 'Filter nodes',
    oninput: (e) => {
      S.query = e.target.value.trim().toLowerCase();
      applyFilter();
    },
  });
  el.searchWrap = h('label', { class: 'input-icon settings-search', hidden: true }, icon('search'), el.search);
  el.list = h('div', { class: 'alias-list', role: 'list', 'aria-label': 'Nodes' });
  el.empty = h('div', { class: 'alias-empty', hidden: true });
  el.note = h('p', { class: 'settings-note' });
  el.groupSub = h('span', { class: 'settings-sub' });
  el.groupBadge = h('span', { class: 'badge badge-accent', hidden: true });
  el.group = h(
    'details',
    { class: 'settings-group' },
    h(
      'summary',
      { class: 'settings-summary' },
      h('span', { class: 'settings-icon' }, icon('tag')),
      h('span', { class: 'settings-titles' }, h('span', { class: 'settings-title' }, 'Node names'), el.groupSub),
      el.groupBadge,
      h('span', { class: 'chev' }, icon('chevron')),
    ),
    h(
      'div',
      { class: 'settings-content' },
      h(
        'p',
        { class: 'settings-intro' },
        'A node’s readings are published under its name: on the dashboard, in the live feed and in the gateway’s history. Commands still use its radio id.',
      ),
      el.searchWrap,
    ),
    el.list,
    el.empty,
    el.note,
  );
  el.group.open = prefs.get('settings.names.open', true);
  el.group.addEventListener('toggle', () => prefs.set('settings.names.open', el.group.open));

  const dlg = h(
    'dialog',
    { class: 'modal modal-settings', 'aria-labelledby': 'settings-heading' },
    h(
      'div',
      { class: 'modal-head' },
      h('span', { class: 'modal-icon' }, icon('gear')),
      h('h2', { id: 'settings-heading' }, 'Settings'),
      h('button', { class: 'btn-icon', type: 'button', 'aria-label': 'Close', title: 'Close', onclick: requestClose }, icon('x')),
    ),
    h('div', { class: 'modal-body scroll settings-body' }, el.group),
    h('div', { class: 'modal-foot' }, el.status, h('div', { class: 'spacer' }), el.closeBtn, el.saveBtn),
  );
  dlg.addEventListener('cancel', (e) => {
    if (!confirmDiscard()) e.preventDefault();
  });
  dlg.addEventListener('close', onClosed);
  // Backdrop: only a press that starts *and* ends outside the panel closes it
  // (a text selection dragged out of an input must not)
  let downOutside = false;
  dlg.addEventListener('pointerdown', (e) => {
    downOutside = e.target === dlg;
  });
  dlg.addEventListener('click', (e) => {
    if (e.target === dlg && downOutside) requestClose();
  });
  document.body.append(dlg);
  S.dlg = dlg;
  S.poller = new Poller(load, POLL_MS);
  paintSummary();
}

/** Open the dialog; with {node}, focus that node's name field. */
export function openSettings({ node } = {}) {
  if (!S.dlg) buildDialog();
  S.focusNode = node || null;
  if (S.dlg.open) {
    if (node && S.loaded) focusRow(node);
    return;
  }
  S.el.list.replaceChildren(h('div', { class: 'alias-empty' }, h('span', { class: 'spinner' }), 'Loading nodes…'));
  S.el.empty.hidden = true;
  refresh();
  S.dlg.showModal();
  S.poller.start();
}

/**
 * Wire the top bar's gear button. onChange({names} | {history}) runs after
 * names are saved or history is renamed, so the page can refresh.
 */
export function initSettings({ onChange } = {}) {
  if (onChange) S.onChange = onChange;
  const btn = document.getElementById('settings-btn');
  if (!btn) return;
  btn.replaceChildren(icon('gear'));
  btn.title = 'Settings';
  btn.setAttribute('aria-label', 'Settings');
  btn.addEventListener('click', () => openSettings());
}
