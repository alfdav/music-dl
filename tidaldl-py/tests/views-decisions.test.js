const { describe, expect, test } = require('bun:test');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');

const viewsSource = readFileSync(
  join(import.meta.dir, '../tidal_dl/gui/static/views.js'),
  'utf8',
);

function classListFor(node) {
  return {
    add(...names) {
      const set = new Set(String(node.className || '').split(/\s+/).filter(Boolean));
      names.forEach(name => set.add(name));
      node.className = [...set].join(' ');
    },
    remove(...names) {
      const set = new Set(String(node.className || '').split(/\s+/).filter(Boolean));
      names.forEach(name => set.delete(name));
      node.className = [...set].join(' ');
    },
  };
}

function createNode(tag) {
  const node = {
    tag,
    className: '',
    children: [],
    parentNode: null,
    isConnected: false,
    style: {},
    classList: null,
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = node;
      child.isConnected = node.isConnected;
      node.children.push(child);
      return child;
    },
    removeChild(child) {
      node.children = node.children.filter(existing => existing !== child);
      child.parentNode = null;
      child.isConnected = false;
      return child;
    },
    replaceWith(next) {
      const parent = node.parentNode;
      if (!parent) return;
      const index = parent.children.indexOf(node);
      next.parentNode = parent;
      next.isConnected = parent.isConnected;
      parent.children[index] = next;
      node.parentNode = null;
      node.isConnected = false;
    },
    remove() {
      if (node.parentNode) node.parentNode.removeChild(node);
    },
    querySelector(selector) {
      return node.querySelectorAll(selector)[0] || null;
    },
    querySelectorAll(selector) {
      const wanted = selector.startsWith('.') ? selector.slice(1) : selector;
      const matches = [];
      const visit = (child) => {
        const classes = String(child.className || '').split(/\s+/);
        if (classes.includes(wanted)) matches.push(child);
        (child.children || []).forEach(visit);
      };
      node.children.forEach(visit);
      return matches;
    },
    addEventListener() {},
    setAttribute() {},
    set textContent(value) { this._text = String(value); this.children = []; },
    get textContent() { return (this._text || '') + this.children.map(child => child.textContent).join(''); },
  };
  node.classList = classListFor(node);
  return node;
}

function createConnectedContainer() {
  const container = createNode('div');
  container.isConnected = true;
  return container;
}

function createH() {
  const h = (tag, props = {}, ...children) => {
    const node = createNode(tag);
    Object.assign(node, props);
    if (!node.classList || typeof node.classList.add !== 'function') {
      node.classList = classListFor(node);
    }
    children.forEach(child => {
      if (typeof child === 'string' || typeof child === 'number') {
        const text = createNode('#text');
        text.textContent = String(child);
        node.appendChild(text);
      } else if (child) {
        node.appendChild(child);
      }
    });
    return node;
  };
  const textEl = (tag, value, className) => h(tag, { textContent: value, className });
  return { h, textEl };
}

function loadHomeRenderer(api, extras = {}) {
  const functionBody = viewsSource
    .split('async function renderHome(container) {')[1]
    ?.split('\nfunction _getContinueListeningState')[0];
  if (!functionBody) throw new Error('Home renderer not found');

  const { h, textEl } = createH();
  return new Function(
    'api', 'h', 'textEl', 'document', '_greeting', '_renderContinueListening',
    '_renderHomeCold', '_renderHomeGrid', '_renderRecentStrip', 'recentlyPlayed',
    `async function renderHome(container) {${functionBody}\nreturn renderHome;`,
  )(
    api, h, textEl, { createTextNode: value => h('span', { textContent: value }) },
    extras._greeting || (() => 'Good afternoon,'),
    extras._renderContinueListening || (() => {}),
    extras._renderHomeCold || (() => {}),
    extras._renderHomeGrid || (() => {}),
    extras._renderRecentStrip || (() => {}),
    extras.recentlyPlayed || [],
  );
}

function loadContinueListeningRenderer(state, store) {
  const start = viewsSource.indexOf('function _getContinueListeningState() {');
  const end = viewsSource.indexOf('function _renderHomeCold(');
  const block = start >= 0 && end > start ? viewsSource.slice(start, end) : '';
  if (!block.includes('function _renderContinueListening')) {
    throw new Error('continue listening helpers not found');
  }

  const { h, textEl } = createH();
  const localStorage = {
    getItem: (key) => (Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null),
    setItem: (key, value) => { store[key] = value; },
    removeItem: (key) => { delete store[key]; },
  };

  return new Function(
    'state', 'localStorage', '_trackKey', 'formatTime', 'h', 'textEl',
    'artGradient', 'a11yClick', 'audio', '_findTrackIndex', 'playTrack',
    `${block}\nreturn { _renderContinueListening, _getContinueListeningState };`,
  )(
    state,
    localStorage,
    (track) => String(track.id),
    (seconds) => {
      const m = Math.floor(seconds / 60);
      const s = Math.floor(seconds % 60);
      return `${m}:${String(s).padStart(2, '0')}`;
    },
    h,
    textEl,
    () => 'gradient',
    () => {},
    { addEventListener() {} },
    () => 0,
    () => {},
  );
}

function loadRecentStripRenderer(recentlyPlayed) {
  const start = viewsSource.indexOf('function _renderRecentStrip(container) {');
  const end = viewsSource.indexOf('// ---- SEARCH VIEW ----');
  const block = start >= 0 && end > start ? viewsSource.slice(start, end) : '';
  if (!block.includes('function _renderRecentStrip')) {
    throw new Error('recent strip renderer not found');
  }

  const { h, textEl } = createH();
  return new Function(
    'h', 'textEl', 'recentlyPlayed', 'feelingLucky', 'artGradient',
    'a11yClick', 'navigate', 'startPlaybackFromList',
    `${block}\nreturn _renderRecentStrip;`,
  )(h, textEl, recentlyPlayed, () => {}, () => 'gradient', () => {}, () => {}, () => {});
}

function paperlaneResume(time) {
  const track = {
    id: 'paperlane',
    name: 'Paperlane / Marlo',
    artist: 'VINCE — Once More',
    duration: 0,
  };
  const store = {
    playerPosition: JSON.stringify({ key: 'paperlane', time }),
  };
  const continueListening = loadContinueListeningRenderer(
    { queue: [track], queueIndex: 0 },
    store,
  );
  const recentlyPlayed = [track];
  return {
    store,
    continueListening,
    recentlyPlayed,
    renderRecentStrip: loadRecentStripRenderer(recentlyPlayed),
  };
}

function offlineHomePayload() {
  return {
    total_plays: 0,
    track_count: 0,
    album_count: 0,
    volume_available: false,
  };
}

function delayedHomeApi() {
  const pending = [];
  return {
    api: () => new Promise((resolve) => { pending.push(resolve); }),
    resolveNext(data) {
      const resolve = pending.shift();
      if (!resolve) throw new Error('no pending /home');
      resolve(data);
    },
  };
}

describe('Home view decisions', () => {
  test('shows an honest error instead of an empty-library state when Home fails', async () => {
    const renderHome = loadHomeRenderer(async () => { throw new Error('HTTP 500'); });
    const container = createConnectedContainer();

    await renderHome(container);

    const text = container.children[0].textContent;
    expect(text).toContain('Could not load Home');
    expect(text).toContain('could not load your library summary');
    expect(text).not.toContain("I'm feeling lucky");
  });

  test('a second Home paint cannot leave two resume tiles or two recent strips', async () => {
    const { store, continueListening, recentlyPlayed, renderRecentStrip } = paperlaneResume(118);
    const renderHome = loadHomeRenderer(async () => offlineHomePayload(), {
      _renderContinueListening: continueListening._renderContinueListening,
      _renderRecentStrip: renderRecentStrip,
      recentlyPlayed,
    });
    const container = createConnectedContainer();

    await renderHome(container);
    store.playerPosition = JSON.stringify({ key: 'paperlane', time: 119 });
    await renderHome(container);

    expect(container.querySelectorAll('.home-wrap')).toHaveLength(1);
    expect(container.querySelectorAll('.continue-card')).toHaveLength(1);
    expect(container.querySelectorAll('.home-recent-section')).toHaveLength(1);
    expect(container.querySelectorAll('.volume-offline-banner')).toHaveLength(1);
    expect(container.textContent).toContain('Your music drive is offline — showing what we remember');
    expect(container.textContent).toContain('Continue Listening');
    expect(container.textContent).toContain('Resume at 1:59');
    expect(container.textContent).not.toContain('Resume at 1:58');
    expect(container.textContent).not.toContain('Now Playing');

    const wrap = container.querySelector('.home-wrap');
    continueListening._renderContinueListening(wrap);
    renderRecentStrip(wrap);
    expect(wrap.querySelectorAll('.continue-card')).toHaveLength(1);
    expect(wrap.querySelectorAll('.home-recent-section')).toHaveLength(1);
  });

  test('a delayed offline /home cannot stack a second resume tile', async () => {
    const { store, continueListening, recentlyPlayed, renderRecentStrip } = paperlaneResume(118);
    const home = delayedHomeApi();
    const renderHome = loadHomeRenderer(home.api, {
      _renderContinueListening: continueListening._renderContinueListening,
      _renderRecentStrip: renderRecentStrip,
      recentlyPlayed,
    });
    const container = createConnectedContainer();

    const firstPaint = renderHome(container);
    const secondPaint = renderHome(container);
    expect(container.querySelectorAll('.home-wrap')).toHaveLength(1);

    home.resolveNext(offlineHomePayload());
    await firstPaint;
    expect(container.querySelectorAll('.continue-card')).toHaveLength(0);

    store.playerPosition = JSON.stringify({ key: 'paperlane', time: 119 });
    home.resolveNext(offlineHomePayload());
    await secondPaint;

    expect(container.querySelectorAll('.home-wrap')).toHaveLength(1);
    expect(container.querySelectorAll('.continue-card')).toHaveLength(1);
    expect(container.querySelectorAll('.home-recent-section')).toHaveLength(1);
    expect(container.querySelectorAll('.volume-offline-banner')).toHaveLength(1);
    expect(container.textContent).toContain('Your music drive is offline — showing what we remember');
    expect(container.textContent).toContain('Continue Listening');
    expect(container.textContent).toContain('Resume at 1:59');
    expect(container.textContent).not.toContain('Resume at 1:58');
  });
});

function loadGroupingDecisionPayload() {
  const helperSource = viewsSource.match(
    /function _groupingDecisionPayload\(assessment, decision, canonicalTitle\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('grouping decision helper not found');
  return new Function(`${helperSource[0]}\nreturn _groupingDecisionPayload;`)();
}

function loadDownloadHistoryRenderer(api, deps = {}) {
  const rendererSource = viewsSource.match(
    /async function loadDownloadHistory\(container\) \{[\s\S]*?\n\}\n\n\/\/ ---- SETTINGS VIEW ----/,
  );
  if (!rendererSource) throw new Error('download history renderer not found');

  function element(tag) {
    return {
      tag,
      className: '',
      children: [],
      style: {},
      attributes: {},
      listeners: {},
      disabled: false,
      hidden: false,
      classList: {
        add(...names) {
          const set = new Set(String(this._owner.className || '').split(/\s+/).filter(Boolean));
          names.forEach(n => set.add(n));
          this._owner.className = [...set].join(' ');
        },
        remove(...names) {
          const set = new Set(String(this._owner.className || '').split(/\s+/).filter(Boolean));
          names.forEach(n => set.delete(n));
          this._owner.className = [...set].join(' ');
        },
      },
      appendChild(child) { this.children.push(child); return child; },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        return child;
      },
      setAttribute(name, value) { this.attributes[name] = String(value); },
      getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; },
      addEventListener(type, fn) {
        this.listeners[type] = this.listeners[type] || [];
        this.listeners[type].push(fn);
      },
      click() {
        const event = { stopPropagation() {}, preventDefault() {} };
        if (typeof this.onclick === 'function') this.onclick(event);
        (this.listeners.click || []).forEach(fn => fn(event));
      },
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const cls = sel.startsWith('.') ? sel.slice(1) : sel;
        const matches = [];
        const visit = (child) => {
          if (String(child.className || '').split(/\s+/).includes(cls)) matches.push(child);
          (child.children || []).forEach(visit);
        };
        this.children.forEach(visit);
        return matches;
      },
      set textContent(value) { this._text = String(value); this.children = []; },
      get textContent() { return (this._text || '') + this.children.map(child => child.textContent).join(''); },
      get firstChild() { return this.children[0] || null; },
    };
  }
  function makeEl(tag) {
    const el = element(tag);
    el.classList._owner = el;
    return el;
  }

  const h = (tag, props = {}, ...children) => {
    const node = makeEl(tag);
    Object.assign(node, props);
    children.forEach(child => {
      if (typeof child === 'string' || typeof child === 'number') {
        const t = makeEl('#text');
        t.textContent = String(child);
        node.appendChild(t);
      } else if (child) {
        node.appendChild(child);
      }
    });
    return node;
  };
  const textEl = (tag, text, className) => {
    const node = makeEl(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  };

  const _dlStats = deps._dlStats || { active: 0, queued: 0, done: 0, failed: 0 };
  const doc = deps.document || {
    getElementById: () => null,
    querySelectorAll: () => [],
  };

  return new Function(
    'api',
    'apiTidal',
    'document',
    'h',
    'textEl',
    'svgIcon',
    '_dlArtThumb',
    '_dlStats',
    '_dlHistoryFilter',
    '_updateDlSummary',
    '_syncDlQueueControlsVisibility',
    'qualityClass',
    'qualityLabel',
    'qualityTitle',
    '_timeAgo',
    'toast',
    '_ensureGlobalSSE',
    'refreshActiveDownloads',
    '_revealActionLabel',
    '_revealedToastText',
    'inlineConfirm',
    'showContextMenu',
    'navigate',
    'playTrack',
    '_cloneQueueTrack',
    'state',
    `const ICONS = { music: '<svg></svg>', folder: '<svg></svg>' };
let _queueEntrySeq = 0;
${rendererSource[0]}
return loadDownloadHistory;`,
  )(
    api,
    deps.apiTidal || (async () => ({})),
    doc,
    h,
    textEl,
    () => makeEl('span'),
    () => makeEl('div'),
    _dlStats,
    deps._dlHistoryFilter || 'all',
    deps._updateDlSummary || (() => {}),
    deps._syncDlQueueControlsVisibility || (() => {}),
    () => 'hires',
    () => 'HI-RES',
    () => '',
    ts => (ts ? String(ts) : ''),
    deps.toast || (() => {}),
    deps._ensureGlobalSSE || (() => {}),
    deps.refreshActiveDownloads || (() => {}),
    () => 'Reveal',
    () => 'Revealed',
    () => {},
    () => {},
    () => {},
    () => {},
    t => ({ ...t }),
    { queueOriginal: [], queue: [], queueIndex: -1 },
  );
}

function historyPaintContainer() {
  return {
    children: [],
    appendChild(child) { this.children.push(child); return child; },
    get firstChild() { return this.children[0] || null; },
    removeChild(child) {
      const index = this.children.indexOf(child);
      if (index >= 0) this.children.splice(index, 1);
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const cls = sel.startsWith('.') ? sel.slice(1) : sel;
      const matches = [];
      const visit = (child) => {
        if (String(child.className || '').split(/\s+/).includes(cls)) matches.push(child);
        (child.children || []).forEach(visit);
      };
      this.children.forEach(visit);
      return matches;
    },
  };
}

function downloadHistoryPayload() {
  return {
    downloads: [
      {
        id: 2083,
        track_id: 100000001,
        status: 'done',
        name: 'La brisa fría (Remastered 30 años)',
        artist: 'Mateo Rios',
        album: 'Clásicos de la Comarca 30 Años (Remastered & Expanded)',
        finished_at: 1788220450,
        quality: 'HI_RES_LOSSLESS',
      },
      {
        id: 2082,
        track_id: 118,
        status: 'done',
        name: 'The Signal',
        artist: 'Harbor Kids',
        album: 'The Hits--Volume One',
        finished_at: 1787062484,
        quality: 'HI_RES_LOSSLESS',
      },
    ],
  };
}

describe('album grouping review decisions', () => {
  test('keeps signatures and includes title only when grouping', () => {
    const payload = loadGroupingDecisionPayload();
    const assessment = { left_signature: 'left', right_signature: 'right' };

    expect(payload(assessment, 'group_together', 'Album')).toEqual({
      left_signature: 'left',
      right_signature: 'right',
      decision: 'group_together',
      canonical_title: 'Album',
    });
    expect(payload(assessment, 'keep_separate', 'Album')).toEqual({
      left_signature: 'left',
      right_signature: 'right',
      decision: 'keep_separate',
      canonical_title: null,
    });
  });
});

describe('download history decisions', () => {
  test('failed download history visibly renders persisted error reason', async () => {
    const reason = 'Quality mismatch: requested HI_RES_LOSSLESS but received HIGH with codec aac.';
    const retried = [];
    const loadDownloadHistory = loadDownloadHistoryRenderer(
      async () => ({
        downloads: [{ track_id: 118, name: 'Song', status: 'error', error: reason }],
      }),
      {
        apiTidal: async (path, opts) => {
          retried.push({ path, opts });
          return { status: 'queued' };
        },
      },
    );
    const container = historyPaintContainer();

    await loadDownloadHistory(container);

    const card = container.children[0];
    const retryBtn = card.querySelector('.dl-retry-btn');
    expect(card.className).toContain('dl-card-error');
    expect(card.textContent).toContain(reason);
    expect(card.textContent).toContain('Failed');
    expect(retryBtn).toBeTruthy();
    expect(retryBtn.textContent).toBe('Retry');
    expect(retryBtn.disabled).toBe(false);

    await retryBtn.click();
    expect(retried).toEqual([
      { path: '/download', opts: { method: 'POST', body: { track_ids: [118] } } },
    ]);
  });

  test('failed download history without a reason retains retry controls', async () => {
    const retried = [];
    const loadDownloadHistory = loadDownloadHistoryRenderer(
      async () => ({
        downloads: [{ track_id: 118, name: 'Song', status: 'error', error: '' }],
      }),
      {
        apiTidal: async (path, opts) => {
          retried.push({ path, opts });
          return { status: 'queued' };
        },
      },
    );
    const container = historyPaintContainer();

    await loadDownloadHistory(container);

    const card = container.children[0];
    const retryBtn = card.querySelector('.dl-retry-btn');
    expect(card.className).toContain('dl-card-error');
    expect(card.textContent).toBe('SongFailedRetry');
    expect(card.querySelector('.dl-error-line')).toBeNull();
    expect(retryBtn).toBeTruthy();
    expect(retryBtn.disabled).toBe(false);

    await retryBtn.click();
    expect(retried).toEqual([
      { path: '/download', opts: { method: 'POST', body: { track_ids: [118] } } },
    ]);
  });

  test('unavailable download history card gets error styling and usable retry control', async () => {
    const loadDownloadHistory = loadDownloadHistoryRenderer(async () => ({
      downloads: [{ track_id: 222, name: 'Gone Track', status: 'unavailable', error: 'Removed from Tidal' }],
    }));
    const container = historyPaintContainer();

    await loadDownloadHistory(container);

    const card = container.children[0];
    expect(card.className).toContain('dl-card-error');
    expect(card.textContent).toContain('Unavailable');
    expect(card.textContent).toContain('Removed from Tidal');
    expect(card.querySelector('.dl-retry-btn').disabled).toBe(false);
  });

  test('history payload with two done items paints both cards, newest first', async () => {
    const loadDownloadHistory = loadDownloadHistoryRenderer(async () => downloadHistoryPayload());
    const container = historyPaintContainer();

    await loadDownloadHistory(container);

    const cards = container.children.filter(child =>
      String(child.className || '').includes('dl-history-card'),
    );
    expect(cards).toHaveLength(2);
    expect(cards[0].textContent).toContain('La brisa fría (Remastered 30 años)');
    expect(cards[0].textContent).toContain('Mateo Rios');
    expect(cards[1].textContent).toContain('The Signal');
    expect(cards[1].textContent).toContain('Harbor Kids');
  });

  test('finished downloads schedule a history reload so a new done row can paint', () => {
    const completeFn = viewsSource.split('function _dlComplete(trackId, success) {')[1];
    expect(completeFn).toBeTruthy();
    const completeBody = completeFn.split('function _ensureGlobalSSE')[0];
    expect(completeBody).toContain('_scheduleHistoryReload()');
  });
});

function loadArtistGroupingHelper() {
  const functionBody = viewsSource
    .split('function _groupArtistTracks(tracks) {')[1]
    ?.split('\nasync function loadLibraryArtistGrouped')[0];

  if (!functionBody) throw new Error('artist grouping helper not found');

  return new Function(
    `function _groupArtistTracks(tracks) {${functionBody}\nreturn _groupArtistTracks;`,
  )();
}

function loadTidalResetHelpers(deps = {}) {
  const helperSource = viewsSource.match(
    /function _authStateCanReset\(authState\) \{[\s\S]*?\n\}\n\nasync function _resetTidalConnection\(container\) \{[\s\S]*?\n\}/,
  );

  if (!helperSource) throw new Error('Tidal reset helpers not found');

  const cancelCalls = [];
  const helpers = new Function(
    'api',
    '_cancelPendingLogin',
    'loadAuthStatus',
    'refreshStatusLights',
    'toast',
    '_setRemotePlaybackUnavailable',
    `${helperSource[0]}
return { _authStateCanReset, _resetTidalConnection };`,
  )(
    deps.api || (async () => ({})),
    deps.cancelPendingLogin || (() => { cancelCalls.push('cancelPendingLogin'); }),
    deps.loadAuthStatus || (async () => {}),
    deps.refreshStatusLights || (async () => {}),
    deps.toast || (() => {}),
    deps.clearRemote || (() => {}),
  );

  return { ...helpers, cancelCalls };
}

function wireTidalResetButton(deps = {}) {
  const block = viewsSource.match(
    /if \(_authStateCanReset\(data\.auth_state\)\) \{[\s\S]*?row\.appendChild\(resetBtn\);\n    \}/,
  );
  if (!block) throw new Error('Tidal reset button wiring not found');

  const listeners = [];
  const button = {
    addEventListener(type, listener) {
      if (type === 'click') listeners.push(listener);
    },
    click() {
      listeners.forEach(listener => listener());
    },
  };
  const row = { appendChild() {} };

  new Function(
    'data',
    '_authStateCanReset',
    'textEl',
    'inlineConfirm',
    '_resetTidalConnection',
    'container',
    'row',
    block[0],
  )(
    { auth_state: 'expired' },
    () => true,
    () => button,
    deps.inlineConfirm,
    deps.reset,
    {},
    row,
  );

  return button;
}

function loadAlbumFilterHelper() {
  const helperSource = viewsSource.match(
    /function _filterTidalAlbums\(items, qualityFilter, ratingFilter\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('album filter helper not found');
  return new Function(`${helperSource[0]}\nreturn _filterTidalAlbums;`)();
}

function loadRecentViewHelpers(recentlyPlayed, now) {
  const functionBody = viewsSource
    .split('function _recentFilterKey(playedAt) {')[1]
    ?.split('\nfunction renderRecentlyPlayed')[0];

  if (!functionBody) throw new Error('recent view helpers not found');

  return new Function(
    'recentlyPlayed',
    'Date',
    '_saveRecent',
    'navigate',
    'localStorage',
    `function _recentFilterKey(playedAt) {${functionBody}\nreturn { _recentFilterKey, _recentFilterCounts, _clearRecentOlderThan30Days };`,
  )(
    recentlyPlayed,
    { now: () => now },
    () => {},
    () => {},
    { getItem: () => null, setItem: () => {} },
  );
}

function loadRecentSync(recentlyPlayed, api) {
  const playerSource = readFileSync(join(import.meta.dir, '../tidal_dl/gui/static/player.js'), 'utf8');
  const functionBody = playerSource
    .split('async function _syncRecentFromServer() {')[1]
    ?.split('\nfunction updatePlayerHeart()')[0];

  if (!functionBody) throw new Error('recent sync helper not found');

  return new Function(
    'api',
    'recentlyPlayed',
    'MAX_RECENT',
    '_trackKey',
    '_saveRecent',
    'console',
    `async function _syncRecentFromServer() {${functionBody}\nreturn _syncRecentFromServer;`,
  )(
    api,
    recentlyPlayed,
    50,
    track => track.id || track.path || track.local_path || '',
    () => {},
    { warn: () => {} },
  );
}

describe('library view decisions', () => {
  test('keeps artists grouped when a later page crosses an artist boundary', () => {
    const groupArtistTracks = loadArtistGroupingHelper();
    const firstPage = [
      { artist: '*NSYNC', album: 'Hits', track_number: 1 },
      { artist: 'Adele', album: '19', track_number: 1 },
    ];
    const nextPage = [
      { artist: 'Adele', album: '21', track_number: 1 },
      { artist: 'Agnes Fredenberg', album: 'Solitude', track_number: 1 },
    ];

    const groups = groupArtistTracks(firstPage.concat(nextPage));

    expect(groups.map(group => group.artist)).toEqual([
      '*NSYNC',
      'Adele',
      'Agnes Fredenberg',
    ]);
    expect(groups[1].tracks).toHaveLength(2);
  });
});

describe('Tidal connection reset decisions', () => {
  test('shows reset only for existing or unhealthy credentials', () => {
    const { _authStateCanReset } = loadTidalResetHelpers();

    expect(_authStateCanReset('connected')).toBe(true);
    expect(_authStateCanReset('credentials_ready')).toBe(true);
    expect(_authStateCanReset('expired')).toBe(true);
    expect(_authStateCanReset('unavailable')).toBe(true);
    expect(_authStateCanReset('not_configured')).toBe(false);
  });

  test('waits for in-page confirmation before invoking reset', () => {
    let resetCalls = 0;
    let confirmation;
    const button = wireTidalResetButton({
      inlineConfirm: (message, onYes) => { confirmation = { message, onYes }; },
      reset: () => { resetCalls += 1; },
    });

    button.click();

    expect(resetCalls).toBe(0);
    expect(confirmation.message).toBe(
      'This signs this device out of Tidal. The next Connect adds a new device session to the Tidal account.',
    );
    confirmation.onYes();
    expect(resetCalls).toBe(1);
    expect(viewsSource).not.toContain("window.confirm('Reset the saved Tidal connection?");
  });

  test('confirm resets once without starting login and refreshes both auth surfaces', async () => {
    const calls = [];
    const container = { marker: 'connected' };
    const helpers = loadTidalResetHelpers({
      api: async (path, options) => { calls.push(['api', path, options]); },
      loadAuthStatus: async value => calls.push(['loadAuthStatus', value]),
      refreshStatusLights: async () => calls.push(['refreshStatusLights']),
      toast: (message, kind) => calls.push(['toast', message, kind]),
      clearRemote: value => calls.push(['clearRemote', value]),
    });

    const result = await helpers._resetTidalConnection(container);

    expect(result).toBe(true);
    expect(calls.filter(call => call[0] === 'api')).toEqual([
      ['api', '/auth/reset', { method: 'POST' }],
    ]);
    expect(helpers.cancelCalls).toEqual(['cancelPendingLogin']);
    expect(calls).toContainEqual(['clearRemote', false]);
    expect(calls).toContainEqual(['loadAuthStatus', container]);
    expect(calls).toContainEqual(['refreshStatusLights']);
    expect(calls).toContainEqual(['toast', 'Tidal connection reset', 'success']);
  });

  test('failure keeps rendered status and reports error', async () => {
    const calls = [];
    const container = { marker: 'connected' };
    const helpers = loadTidalResetHelpers({
      api: async () => { throw new Error('local failure'); },
      loadAuthStatus: async () => calls.push(['loadAuthStatus']),
      refreshStatusLights: async () => calls.push(['refreshStatusLights']),
      toast: (message, kind) => calls.push(['toast', message, kind]),
    });

    const result = await helpers._resetTidalConnection(container);

    expect(result).toBe(false);
    expect(container.marker).toBe('connected');
    expect(calls).toEqual([['toast', 'Could not reset Tidal connection', 'error']]);
    expect(helpers.cancelCalls).toEqual([]);
  });
});

function loadTrackRowHelpers() {
  const playableStart = viewsSource.indexOf('function trackIsPlayable(');
  if (playableStart < 0) throw new Error('trackIsPlayable is missing');
  const unplayableStart = viewsSource.indexOf('function trackRowUnplayable(');
  if (unplayableStart < 0) throw new Error('trackRowUnplayable is missing');
  const playableEnd = viewsSource.indexOf('\nfunction ', playableStart + 1);
  const unplayableEnd = viewsSource.indexOf('\nfunction ', unplayableStart + 1);
  return new Function(
    `${viewsSource.slice(playableStart, playableEnd)}\n${viewsSource.slice(unplayableStart, unplayableEnd)}\nreturn { trackIsPlayable, trackRowUnplayable };`,
  )();
}

describe('track source decisions', () => {
  test('shows local or Tidal source while leaving unknown remote format blank', () => {
    expect(viewsSource).toContain("trackIsPlayable(track) ? 'local' : 'tidal'");
    expect(viewsSource).toContain("className: 'source-tag ' + (trackIsPlayable(track) ? 'local-tag' : 'tidal-tag')");
    expect(viewsSource).toContain("if (track.format) return track.format.toUpperCase();\n  return '';");
  });

  test('hides the track-row download button when the file is already in the library', () => {
    expect(viewsSource).toContain('if (!trackIsPlayable(track) && track.id)');
  });
});

describe('track playability honesty', () => {
  test('treats dead local index rows as unplayable', () => {
    const { trackIsPlayable, trackRowUnplayable } = loadTrackRowHelpers();
    expect(trackIsPlayable({ is_local: true, local_path: '/music/live.flac' })).toBe(true);
    expect(trackIsPlayable({ is_local: true, playable: true, path: '/music/live.flac' })).toBe(true);
    expect(trackIsPlayable({ is_local: true, playable: false, local_path: '/music/dead.flac' })).toBe(false);
    expect(trackIsPlayable({ is_local: true, missing_since: 1700000000, local_path: '/music/dead.flac' })).toBe(false);
    expect(trackIsPlayable({ is_local: true })).toBe(false);
    expect(trackIsPlayable({ is_local: false, id: 91 })).toBe(false);
    expect(trackRowUnplayable({ is_local: false, id: 91 })).toBe(false);
    expect(trackRowUnplayable({ is_local: false, playable: false, id: 91 })).toBe(false);
    expect(trackRowUnplayable({ playable: false, path: '/music/dead.flac' })).toBe(true);
    expect(trackRowUnplayable({ is_local: true, missing_since: 1700000000, local_path: '/music/dead.flac' })).toBe(true);
    expect(trackIsPlayable({
      is_local: true,
      playable: true,
      missing_since: 1700000000,
      local_path: '/music/live.flac',
    })).toBe(true);
    expect(trackRowUnplayable({
      is_local: true,
      playable: true,
      missing_since: 1700000000,
      local_path: '/music/live.flac',
    })).toBe(false);
  });

  test('play/shuffle album queues playable local files only', () => {
    expect(viewsSource).toContain('tracks.filter(trackIsPlayable)');
    expect(viewsSource).not.toContain('tracks.filter(t => t.is_local)');
  });

  test('grays unplayable rows and skips local play', () => {
    expect(viewsSource).toContain("className: 'track' + (isPlaying ? ' playing' : '') + (trackRowUnplayable(track) ? ' unplayable' : '')");
    expect(viewsSource).toContain('if (!trackIsPlayable(track) && !track.id) return;');
  });
});

describe('recent history view decisions', () => {
  test('classifies a normalized current server play as Today', async () => {
    const now = 1_700_000_000_000;
    const recentlyPlayed = [];
    const syncRecentFromServer = loadRecentSync(recentlyPlayed, async () => ({
      tracks: [{ id: 'today', played_at: Math.floor(now / 1000) }],
    }));
    const views = loadRecentViewHelpers(recentlyPlayed, now);

    await syncRecentFromServer();

    expect(views._recentFilterKey(recentlyPlayed[0].played_at)).toBe('today');
    expect(views._recentFilterCounts()).toEqual({ all: 1, today: 1, week: 0, older: 0 });
  });

  test('classifies normalized weekly and older server plays', async () => {
    const now = 1_700_000_000_000;
    const recentlyPlayed = [];
    const syncRecentFromServer = loadRecentSync(recentlyPlayed, async () => ({
      tracks: [
        { id: 'week', played_at: Math.floor((now - 2 * 24 * 60 * 60 * 1000) / 1000) },
        { id: 'older', played_at: Math.floor((now - 31 * 24 * 60 * 60 * 1000) / 1000) },
      ],
    }));
    const views = loadRecentViewHelpers(recentlyPlayed, now);

    await syncRecentFromServer();

    expect(views._recentFilterCounts()).toEqual({ all: 2, today: 0, week: 1, older: 1 });
  });

  test('clears only server entries older than 30 days after normalization', async () => {
    const now = 1_700_000_000_000;
    const recentlyPlayed = [];
    const syncRecentFromServer = loadRecentSync(recentlyPlayed, async () => ({
      tracks: [
        { id: 'recent', played_at: Math.floor((now - 2 * 24 * 60 * 60 * 1000) / 1000) },
        { id: 'old', played_at: Math.floor((now - 31 * 24 * 60 * 60 * 1000) / 1000) },
      ],
    }));
    const views = loadRecentViewHelpers(recentlyPlayed, now);

    await syncRecentFromServer();
    views._clearRecentOlderThan30Days();

    expect(recentlyPlayed).toEqual([
      { id: 'recent', played_at: now - 2 * 24 * 60 * 60 * 1000 },
    ]);
  });
});

function loadApplyQueueCountsFromEvent() {
  const start = viewsSource.indexOf('function setDlBadge(count) {');
  const end = viewsSource.indexOf('function applyActiveSnapshot(');
  if (start < 0 || end <= start) throw new Error('download queue count helpers not found');
  const helperBlock = viewsSource.slice(start, end);

  function classListForNode(node) {
    return {
      add(...names) {
        const set = new Set(String(node.className || '').split(/\s+/).filter(Boolean));
        names.forEach(n => set.add(n));
        node.className = [...set].join(' ');
      },
      remove(...names) {
        const set = new Set(String(node.className || '').split(/\s+/).filter(Boolean));
        names.forEach(n => set.delete(n));
        node.className = [...set].join(' ');
      },
    };
  }

  const summary = {
    className: 'dl-card dl-batch-summary',
    removed: false,
    children: [],
    querySelector(sel) {
      if (sel === '.dl-card-status') {
        return this.children.find(child => String(child.className || '').includes('dl-card-status'));
      }
      if (sel === '.dl-card-name') {
        return this.children.find(child => String(child.className || '').includes('dl-card-name'));
      }
      return null;
    },
    remove() {
      this.removed = true;
      activeEl.children = activeEl.children.filter(child => child !== this);
    },
  };
  const running = { className: 'dl-card', 'data-dl-id': '1' };
  const activeEl = {
    children: [summary, running],
    querySelector(sel) {
      if (sel === '.dl-batch-summary') {
        return this.children.find(child => String(child.className || '').includes('dl-batch-summary')) || null;
      }
      return null;
    },
    prepend(node) {
      this.children.unshift(node);
    },
  };
  const activeLabel = { textContent: 'Active · 0' };
  const summarySub = { textContent: '' };
  const queueControls = { hidden: true };
  const badge = { textContent: '2', style: { display: '' } };
  const h = (tag, props = {}) => {
    const node = { tag, ...props, children: [], appendChild(child) { this.children.push(child); return child; } };
    node.classList = classListForNode(node);
    return node;
  };
  const textEl = (tag, value, className) => ({ tag, textContent: value, className });
  const doc = {
    getElementById(id) {
      if (id === 'dl-active') return activeEl;
      if (id === 'dl-badge') return badge;
      if (id === 'dl-active-label') return activeLabel;
      if (id === 'dl-summary-sub') return summarySub;
      if (id === 'dl-queue-controls') return queueControls;
      return null;
    },
  };
  const loaded = new Function(
    'document',
    'h',
    'textEl',
    '_setQueuePaused',
    '_queuedLabel',
    `${helperBlock}\nreturn { applyQueueCountsFromEvent, _dlStats };`,
  )(
    doc,
    h,
    textEl,
    () => {},
    count => count + (count === 1 ? ' track queued' : ' tracks queued'),
  );

  return {
    fn: loaded.applyQueueCountsFromEvent,
    stats: loaded._dlStats,
    dom: { summary, activeEl, badge, activeLabel, summarySub, queueControls },
  };
}

function createDownloadsHarness(opts = {}) {
  const start = viewsSource.indexOf('const _downloading = new Set();');
  const end = viewsSource.indexOf('// ---- SETTINGS VIEW ----');
  if (start < 0 || end <= start) throw new Error('downloads view block not found');
  const block = viewsSource.slice(start, end);

  function classList(node) {
    return {
      add(...names) {
        const set = new Set(String(node.className || '').split(/\s+/).filter(Boolean));
        names.forEach(n => set.add(n));
        node.className = [...set].join(' ');
      },
      remove(...names) {
        const set = new Set(String(node.className || '').split(/\s+/).filter(Boolean));
        names.forEach(n => set.delete(n));
        node.className = [...set].join(' ');
      },
      contains(name) {
        return String(node.className || '').split(/\s+/).includes(name);
      },
    };
  }

  function matchesSelector(node, selector) {
    if (!node || typeof node !== 'object') return false;
    const attrMatch = selector.match(/^\[([^=\]]+)="([^"]*)"\]$/);
    if (attrMatch) {
      return node.getAttribute(attrMatch[1]) === attrMatch[2];
    }
    if (selector === '.dl-card:not(.dl-batch-summary):not(.dl-empty)') {
      return node.classList.contains('dl-card')
        && !node.classList.contains('dl-batch-summary')
        && !node.classList.contains('dl-empty');
    }
    if (selector === '.dl-clear-btn[data-clear-status]') {
      return node.classList.contains('dl-clear-btn') && node.getAttribute('data-clear-status') != null;
    }
    if (selector.startsWith('#')) return node.id === selector.slice(1);
    if (selector.startsWith('.')) return node.classList.contains(selector.slice(1));
    return node.tag === selector;
  }

  function makeNode(tag) {
    const node = {
      tag,
      id: '',
      className: '',
      children: [],
      parentNode: null,
      style: {},
      attributes: {},
      listeners: {},
      disabled: false,
      hidden: false,
      appendChild(child) {
        if (child.parentNode) child.parentNode.removeChild(child);
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      prepend(child) {
        if (child.parentNode) child.parentNode.removeChild(child);
        child.parentNode = this;
        this.children.unshift(child);
        return child;
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      remove() {
        if (this.parentNode) this.parentNode.removeChild(this);
      },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) {
        if (Object.prototype.hasOwnProperty.call(this.attributes, k)) return this.attributes[k];
        if (Object.prototype.hasOwnProperty.call(this, k) && this[k] != null) return String(this[k]);
        return null;
      },
      addEventListener(type, fn) {
        this.listeners[type] = this.listeners[type] || [];
        this.listeners[type].push(fn);
      },
      async click() {
        const ev = { stopPropagation() {}, preventDefault() {} };
        if (typeof this.onclick === 'function') await this.onclick(ev);
        for (const fn of this.listeners.click || []) await fn(ev);
      },
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const out = [];
        const visit = (n) => {
          if (matchesSelector(n, sel)) out.push(n);
          (n.children || []).forEach(visit);
        };
        this.children.forEach(visit);
        return out;
      },
      set textContent(v) { this._text = String(v); this.children = []; },
      get textContent() { return (this._text || '') + this.children.map(c => c.textContent).join(''); },
      get firstChild() { return this.children[0] || null; },
    };
    node.classList = classList(node);
    return node;
  }

  const h = (tag, props = {}, ...children) => {
    const node = makeNode(tag);
    Object.assign(node, props);
    for (const [k, v] of Object.entries(props)) {
      if (k.includes('-') && v != null) node.setAttribute(k, v);
    }
    children.forEach(child => {
      if (typeof child === 'string' || typeof child === 'number') {
        const t = makeNode('#text');
        t.textContent = String(child);
        node.appendChild(t);
      } else if (child) {
        node.appendChild(child);
      }
    });
    return node;
  };
  const textEl = (tag, value, className) => h(tag, { textContent: value, className: className || '' });

  const root = makeNode('div');
  const badge = h('span', { id: 'dl-badge', textContent: '0' });
  badge.style.display = 'none';
  root.appendChild(badge);
  const viewContainer = h('div', { id: 'view' });
  root.appendChild(viewContainer);

  const document = {
    getElementById(id) {
      const find = (n) => {
        if (n.id === id) return n;
        for (const c of n.children || []) {
          const hit = find(c);
          if (hit) return hit;
        }
        return null;
      };
      return find(root);
    },
    querySelector(sel) { return root.querySelector(sel); },
    querySelectorAll(sel) { return root.querySelectorAll(sel); },
  };

  const toasts = [];
  const confirmations = [];
  const apiCalls = [];
  const timers = [];
  let nextTimerId = 1;
  const sseInstances = [];
  let pendingConfirm = null;

  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.onmessage = null;
      this.onerror = null;
      this.closed = false;
      sseInstances.push(this);
    }
    emit(payload) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(payload) });
    }
    close() { this.closed = true; }
  }

  const fakeSetTimeout = (fn, ms) => {
    const entry = { id: nextTimerId++, fn, ms, cleared: false };
    timers.push(entry);
    return entry.id;
  };
  const fakeClearTimeout = (id) => {
    const entry = timers.find(t => t.id === id);
    if (entry) entry.cleared = true;
  };

  const apiFn = async (path, callOpts) => {
    apiCalls.push({ path, opts: callOpts });
    if (opts.api) return opts.api(path, callOpts);
    return {};
  };

  const exports = new Function(
    'document', 'h', 'textEl', 'svgIcon', 'ICONS', 'artGradient',
    'api', 'apiTidal', 'toast', 'inlineConfirm', 'showContextMenu',
    'qualityClass', 'qualityLabel', 'qualityTitle',
    '_revealActionLabel', '_revealedToastText',
    'navigate', 'playTrack', 'state', 'CSS', 'EventSource',
    'setTimeout', 'clearTimeout',
    `${block}
return {
  renderDownloads,
  loadDownloadHistory,
  updateActiveDownload,
  applyActiveSnapshot,
  applyQueueCountsFromEvent,
  refreshActiveDownloads,
  refreshDlBadge,
  _dlStats,
  getSSE: () => _globalSSE,
};`,
  )(
    document,
    h,
    textEl,
    () => makeNode('span'),
    { close: '<svg/>', check: '<svg/>', music: '<svg/>', folder: '<svg/>' },
    () => 'linear-gradient(#000, #111)',
    apiFn,
    opts.apiTidal || (async () => ({})),
    (message, type) => toasts.push({ message, type }),
    (message, onYes) => {
      confirmations.push({ message, onYes });
      if (opts.autoConfirm !== false) {
        pendingConfirm = Promise.resolve(onYes());
        return pendingConfirm;
      }
    },
    () => {},
    () => 'lossless',
    q => String(q || ''),
    q => String(q || ''),
    () => 'Reveal',
    () => 'Revealed',
    () => {},
    () => {},
    { queueOriginal: [], queue: [], queueIndex: -1 },
    { escape: s => s },
    FakeEventSource,
    fakeSetTimeout,
    fakeClearTimeout,
  );

  async function flushMicrotasks() {
    if (pendingConfirm) {
      const p = pendingConfirm;
      pendingConfirm = null;
      await p;
    }
    for (let i = 0; i < 6; i++) await Promise.resolve();
  }

  async function flushTimers(maxMs = 500) {
    const due = timers.filter(t => !t.cleared && t.ms <= maxMs);
    for (const t of due) {
      t.cleared = true;
      await t.fn();
    }
    await flushMicrotasks();
  }

  return {
    ...exports,
    root,
    viewContainer,
    badge,
    document,
    toasts,
    confirmations,
    apiCalls,
    timers,
    sseInstances,
    flushMicrotasks,
    flushTimers,
  };
}

describe('download badge and requeue decisions', () => {
  test('badge is an absolute count from queue-state, not a local delta', () => {
    expect(viewsSource).toContain('function refreshDlBadge()');
    expect(viewsSource).toContain("api('/downloads/queue-state')");
    expect(viewsSource).toContain('setDlBadge(qs.active_count || 0)');
    expect(viewsSource).not.toMatch(/updateDlBadge\(\s*1\s*\)/);
    expect(viewsSource).not.toMatch(/updateDlBadge\(\s*-1\s*\)/);
    expect(viewsSource).not.toMatch(/updateDlBadge\(data\.count/);
    expect(viewsSource).not.toMatch(/updateDlBadge\(result\.missing\)/);
    expect(viewsSource).not.toMatch(/updateDlBadge\(missingTracks\.length\)/);
    expect(viewsSource).not.toMatch(/updateDlBadge\(nonLocal\.length\)/);
    expect(viewsSource).not.toMatch(/updateDlBadge\(resp\.count\)/);
  });

  test('clear history buttons refresh counts and badge while preserving unrelated history', async () => {
    let history = [
      { track_id: 1, name: 'Done Track', status: 'done', finished_at: 200 },
      { track_id: 2, name: 'Failed Track', status: 'error', error: 'HTTP 500', finished_at: 190 },
    ];
    let activeCount = 3;

    const harness = createDownloadsHarness({
      api: async (path, opts) => {
        if (path === '/downloads/history' && opts?.method === 'DELETE') {
          history = [];
          return { deleted: 1 };
        }
        if (path === '/downloads/history') return { downloads: history.slice() };
        if (path === '/downloads/history?status=error' && opts?.method === 'DELETE') {
          history = history.filter(item => item.status !== 'error' && item.status !== 'unavailable');
          return { deleted: 1 };
        }
        if (path === '/downloads/history?status=done' && opts?.method === 'DELETE') {
          history = history.filter(item => item.status !== 'done');
          return { deleted: 1 };
        }
        if (path === '/downloads/active/snapshot') return { active: [], queued_count: 0 };
        if (path === '/downloads/queue-state') return { active_count: activeCount, paused: false };
        return {};
      },
    });

    harness.renderDownloads(harness.viewContainer);
    await harness.flushTimers();
    await Promise.resolve();

    const clearFailedBtn = harness.document.querySelector('[data-clear-status="error"]');
    const clearDoneBtn = harness.document.querySelector('[data-clear-status="done"]');
    const clearAllBtn = harness.document.querySelector('[data-clear-status="all"]');
    const historyEl = harness.document.getElementById('dl-history');
    const summarySub = harness.document.getElementById('dl-summary-sub');

    expect(clearFailedBtn.disabled).toBe(false);
    expect(clearDoneBtn.disabled).toBe(false);
    expect(clearAllBtn.disabled).toBe(false);
    expect(summarySub.textContent).toContain('1 completed');
    expect(summarySub.textContent).toContain('1 failed');

    // Clear Failed preserves Done item and refreshes badge
    activeCount = 2;
    await clearFailedBtn.click();
    await harness.flushMicrotasks();
    expect(historyEl.textContent).toContain('Done Track');
    expect(historyEl.textContent).not.toContain('Failed Track');
    expect(summarySub.textContent).toContain('1 completed');
    expect(summarySub.textContent).not.toContain('failed');
    expect(clearFailedBtn.disabled).toBe(true);
    expect(clearDoneBtn.disabled).toBe(false);
    expect(harness.badge.textContent).toBe('2');

    // Clear Done when a failed entry exists preserves failed entry and refreshes badge
    history = [
      { track_id: 3, name: 'Done Again', status: 'done', finished_at: 210 },
      { track_id: 4, name: 'Still Failed', status: 'error', error: 'Timeout', finished_at: 205 },
    ];
    await harness.loadDownloadHistory(historyEl);
    activeCount = 1;
    await clearDoneBtn.click();
    await harness.flushMicrotasks();
    expect(historyEl.textContent).toContain('Still Failed');
    expect(historyEl.textContent).not.toContain('Done Again');
    expect(summarySub.textContent).toContain('1 failed');
    expect(summarySub.textContent).not.toContain('completed');
    expect(clearDoneBtn.disabled).toBe(true);
    expect(clearFailedBtn.disabled).toBe(false);
    expect(harness.badge.textContent).toBe('1');

    // Clear All removes remaining history and refreshes badge to 0
    activeCount = 0;
    await clearAllBtn.click();
    await harness.flushMicrotasks();
    expect(historyEl.textContent).toContain('No downloads yet');
    expect(summarySub.textContent).toBe('All clear');
    expect(clearAllBtn.disabled).toBe(true);
    expect(clearFailedBtn.disabled).toBe(true);
    expect(clearDoneBtn.disabled).toBe(true);
    expect(harness.badge.textContent).toBe('0');
    expect(harness.badge.style.display).toBe('none');
  });

  test('Cancel All clears the queued summary without waiting for SSE', () => {
    const cancelBlock = viewsSource.split("cancelBtn.textContent = 'Cancel All';")[1];
    expect(cancelBlock).toBeTruthy();
    expect(cancelBlock).toContain("await api('/downloads/cancel', { method: 'POST' })");
    expect(cancelBlock).toContain('refreshActiveDownloads()');
    expect(viewsSource).toContain('function refreshActiveDownloads()');
    expect(viewsSource).toContain('function applyActiveSnapshot(');
    expect(viewsSource).toContain("api('/downloads/active/snapshot')");
    expect(viewsSource).toContain("data.type === 'cancelled'");
    expect(viewsSource).toContain("count === 1 ? ' track queued' : ' tracks queued'");
  });

  test('Active downloads render from snapshot, not leftover SSE cards', () => {
    expect(viewsSource).toContain('refreshActiveDownloads()');
    expect(viewsSource).toContain("if (data.type === 'upgrade_progress') {");
    expect(viewsSource).toContain("if (data.type !== 'progress') refreshActiveDownloads();");
  });

  test('progress events apply queue counts so the waiting card does not linger', () => {
    const handler = viewsSource.split('_globalSSE.onmessage = (event) => {')[1];
    expect(handler).toBeTruthy();
    expect(handler).toContain("if (data.type === 'progress')");
    expect(handler).toContain('updateActiveDownload(activeEl, data)');
    expect(handler).toContain('applyQueueCountsFromEvent(data)');
    expect(viewsSource).toContain('function applyQueueCountsFromEvent(');
  });

  test('applyQueueCountsFromEvent avoids double-counting queued items, removes summary, and updates badge', () => {
    const apply = loadApplyQueueCountsFromEvent();
    const { summary, activeEl, badge, activeLabel, summarySub, queueControls } = apply.dom;

    apply.fn({
      type: 'progress',
      queued_count: 4,
      active_count: 5,
      paused: false,
    });

    expect(apply.stats.active).toBe(1);
    expect(apply.stats.queued).toBe(4);
    expect(activeLabel.textContent).toBe('Active · 5');
    expect(summarySub.textContent).toBe('1 active · 4 queued');
    expect(badge.textContent).toBe(5);
    expect(queueControls.hidden).toBe(false);

    apply.fn({
      type: 'progress',
      queued_count: 0,
      active_count: 1,
      paused: false,
    });

    expect(apply.stats.active).toBe(1);
    expect(apply.stats.queued).toBe(0);
    expect(activeLabel.textContent).toBe('Active · 1');
    expect(summarySub.textContent).toBe('1 active');
    expect(summary.removed).toBe(true);
    expect(activeEl.children).not.toContain(summary);
    expect(badge.textContent).toBe(1);
    expect(badge.style.display).toBe('');
  });

  test('updateActiveDownload resets queued count when clearing an empty active container', () => {
    const harness = createDownloadsHarness({
      api: async (path) => {
        if (path === '/downloads/history') return { downloads: [] };
        if (path === '/downloads/active/snapshot') return { active: [], queued_count: 0 };
        if (path === '/downloads/queue-state') return { active_count: 0, paused: false };
        return {};
      },
    });
    harness.renderDownloads(harness.viewContainer);
    const activeEl = harness.document.getElementById('dl-active');

    harness.applyQueueCountsFromEvent({ type: 'progress', queued_count: 2, active_count: 3, paused: false });
    harness.updateActiveDownload(activeEl, { type: 'progress', track_id: 99, name: 'Last Track', status: 'downloading' });
    // Simulate queued summary already removed before final track finishes
    const batchSummary = activeEl.querySelector('.dl-batch-summary');
    if (batchSummary) batchSummary.remove();

    harness.updateActiveDownload(activeEl, { type: 'complete', track_id: 99 });

    expect(harness._dlStats.active).toBe(0);
    expect(harness._dlStats.queued).toBe(0);
    expect(harness.document.getElementById('dl-summary-sub').textContent).toBe('All clear');
    expect(harness.document.getElementById('dl-active-label').textContent).toBe('Active · 0');
    expect(harness.document.getElementById('dl-queue-controls').hidden).toBe(true);
  });

  test('Cancel All distinguishes immediate, deferred, zero-count, error, and late reconciliation', async () => {
    let cancelBehavior = async () => ({ status: 'cancelled', count: 2, active_count: 0 });
    let snapshotPayload = {
      active: [{ track_id: 101, name: 'Track One', status: 'downloading', progress: 40 }],
      queued_count: 2,
    };
    let queueStatePayload = { active_count: 3, paused: false };
    let historyPayload = { downloads: [] };

    const harness = createDownloadsHarness({
      api: async (path, opts) => {
        if (path === '/downloads/cancel' && opts?.method === 'POST') return cancelBehavior();
        if (path === '/downloads/active/snapshot') return snapshotPayload;
        if (path === '/downloads/queue-state') return queueStatePayload;
        if (path === '/downloads/history') return historyPayload;
        return {};
      },
    });

    harness.renderDownloads(harness.viewContainer);
    await harness.flushTimers();
    await Promise.resolve();

    const cancelAllBtn = harness.document.querySelector('.dl-ctrl-cancel');
    expect(cancelAllBtn).toBeTruthy();

    // 1. Deferred response
    cancelBehavior = async () => ({ status: 'deferred', count: 0, active_count: 1, deferred: true });
    await cancelAllBtn.click();
    await harness.flushMicrotasks();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Cancellation pending...', type: 'info' });
    expect(harness.toasts.some(t => t.message === 'Downloads cancelled')).toBe(false);
    expect(cancelAllBtn.disabled).toBe(false);
    expect(harness.timers.some(t => !t.cleared && t.ms === 1500)).toBe(true);

    // 2. Late completion reconciliation after deferred request
    snapshotPayload = { active: [], queued_count: 0 };
    queueStatePayload = { active_count: 0, paused: false };
    historyPayload = {
      downloads: [{ track_id: 101, name: 'Track One', status: 'done', quality: 'LOSSLESS', finished_at: 300 }],
    };
    harness.sseInstances[0].emit({ type: 'complete', track_id: 101 });
    await harness.flushTimers(2000);
    expect(harness.badge.textContent).toBe('0');
    expect(harness.badge.style.display).toBe('none');
    expect(harness.document.getElementById('dl-queue-controls').hidden).toBe(true);
    expect(harness.document.getElementById('dl-summary-sub').textContent).toBe('All clear · 1 completed');
    expect(harness.document.getElementById('dl-history').textContent).toContain('Track One');

    // 3. Zero-count response
    harness.toasts.length = 0;
    cancelBehavior = async () => ({ status: 'cancelled', count: 0, active_count: 0 });
    await cancelAllBtn.click();
    await harness.flushMicrotasks();
    expect(harness.toasts.at(-1)).toEqual({ message: 'No queued downloads cancelled', type: 'info' });
    expect(harness.toasts.some(t => t.message === 'Downloads cancelled')).toBe(false);
    expect(cancelAllBtn.disabled).toBe(false);

    // 4. Network / HTTP 503 error restores button for retry
    harness.toasts.length = 0;
    cancelBehavior = async () => {
      const err = new Error('Database busy');
      err.status = 503;
      throw err;
    };
    await cancelAllBtn.click();
    await harness.flushMicrotasks();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Failed to cancel', type: 'error' });
    expect(cancelAllBtn.disabled).toBe(false);

    // 5. Immediate cancellation
    harness.toasts.length = 0;
    cancelBehavior = async () => ({ status: 'cancelled', count: 2, active_count: 0 });
    await cancelAllBtn.click();
    await harness.flushTimers();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Downloads cancelled', type: 'success' });
    expect(cancelAllBtn.disabled).toBe(false);
  });

  test('per-track cancel handles deferred, immediate, zero-count, 503 error, and late reconciliation', async () => {
    let cancelBehavior = async () => ({ status: 'cancelled', count: 1, active_count: 0 });
    let snapshotPayload = {
      active: [{ track_id: 505, name: 'Single Track', status: 'queued', progress: 0 }],
      queued_count: 0,
    };
    let queueStatePayload = { active_count: 1, paused: false };
    let historyPayload = { downloads: [] };

    const harness = createDownloadsHarness({
      api: async (path, opts) => {
        if (path === '/downloads/cancel' && opts?.method === 'POST') return cancelBehavior(opts.body);
        if (path === '/downloads/active/snapshot') return snapshotPayload;
        if (path === '/downloads/queue-state') return queueStatePayload;
        if (path === '/downloads/history') return historyPayload;
        return {};
      },
    });

    harness.renderDownloads(harness.viewContainer);
    await harness.flushTimers();
    await Promise.resolve();

    const getCancelOneBtn = () => harness.document.querySelector('.dl-item-cancel');
    expect(getCancelOneBtn()).toBeTruthy();

    // 1. Deferred per-track cancel keeps button usable for retry and schedules reconciliation
    cancelBehavior = async (body) => {
      expect(body).toEqual({ track_ids: [505] });
      return { status: 'deferred', count: 0, active_count: 1, deferred: true };
    };
    await getCancelOneBtn().click();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Cancellation pending...', type: 'info' });
    expect(harness.toasts.some(t => t.message === 'Download cancelled')).toBe(false);
    expect(getCancelOneBtn().disabled).toBe(false);

    // 2. Zero-count when active worker is still stopping at checkpoint
    harness.toasts.length = 0;
    cancelBehavior = async () => ({ status: 'cancelled', count: 0, active_count: 1 });
    await getCancelOneBtn().click();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Cancellation pending...', type: 'info' });
    expect(getCancelOneBtn().disabled).toBe(false);

    // 3. Zero-count when nothing queued or active
    harness.toasts.length = 0;
    cancelBehavior = async () => ({ status: 'cancelled', count: 0, active_count: 0 });
    await getCancelOneBtn().click();
    expect(harness.toasts.at(-1)).toEqual({ message: 'No queued downloads cancelled', type: 'info' });
    expect(getCancelOneBtn().disabled).toBe(false);

    // 4. HTTP 503 error restores button so user can retry
    harness.toasts.length = 0;
    cancelBehavior = async () => {
      const err = new Error('Service unavailable');
      err.status = 503;
      throw err;
    };
    await getCancelOneBtn().click();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Failed to cancel download', type: 'error' });
    expect(getCancelOneBtn().disabled).toBe(false);

    // 5. Immediate per-track cancel followed by snapshot reconciliation
    harness.toasts.length = 0;
    cancelBehavior = async () => ({ status: 'cancelled', count: 1, active_count: 0 });
    snapshotPayload = { active: [], queued_count: 0 };
    queueStatePayload = { active_count: 0, paused: false };
    await getCancelOneBtn().click();
    expect(harness.toasts.at(-1)).toEqual({ message: 'Download cancelled', type: 'success' });
    await harness.flushTimers();
    expect(harness.document.getElementById('dl-active').textContent).toContain('Your downloads are clear');
    expect(harness.badge.textContent).toBe('0');

    // 6. Late completion reconciliation if deferred track finishes before retry
    snapshotPayload = {
      active: [{ track_id: 606, name: 'Late Track', status: 'downloading', progress: 80 }],
      queued_count: 0,
    };
    queueStatePayload = { active_count: 1, paused: false };
    await harness.refreshActiveDownloads();
    await harness.flushTimers();
    cancelBehavior = async () => ({ status: 'deferred', count: 0, active_count: 1, deferred: true });
    await getCancelOneBtn().click();

    snapshotPayload = { active: [], queued_count: 0 };
    queueStatePayload = { active_count: 0, paused: false };
    historyPayload = {
      downloads: [{ track_id: 606, name: 'Late Track', status: 'done', quality: 'HI_RES_LOSSLESS', finished_at: 400 }],
    };
    harness.sseInstances[0].emit({ type: 'complete', track_id: 606 });
    await harness.flushTimers(2000);
    await Promise.resolve();
    expect(harness.document.getElementById('dl-active').textContent).toContain('Your downloads are clear');
    expect(harness.document.getElementById('dl-history').textContent).toContain('Late Track');
  });

  test('active download card shows Indexing... during post-processing', () => {
    const card = viewsSource.split('function updateActiveDownload(container, data) {')[1];
    expect(card).toBeTruthy();
    expect(card).toContain("data.status === 'indexing'");
    expect(card).toContain('Indexing...');
    expect(card).not.toMatch(/data\.status === 'queued' \? 'Waiting\.\.\.' : 'Downloading'/);
  });

  test('single-track download can be requeued after a missed terminal event', () => {
    const downloadTrack = viewsSource.split('async function downloadTrack(track, btn) {')[1];
    expect(downloadTrack).toBeTruthy();
    expect(downloadTrack).not.toContain('if (_downloading.has(track.id)) return;');
    expect(downloadTrack).toContain('refreshDlBadge()');
    expect(viewsSource).toContain('function _reconcileDownloadUi()');
    expect(viewsSource).toContain('_reconcileDownloadUi()');
    expect(viewsSource).toContain('refreshActiveDownloads()');
    expect(viewsSource).toContain('setTimeout(_reconcileDownloadUi, 1500)');
  });
});

describe('Tidal album filter decisions', () => {
  test('filters albums by quality and rating', () => {
    const filterTidalAlbums = loadAlbumFilterHelper();
    const albums = [
      { id: 1, quality: 'HI_RES_LOSSLESS', explicit: true },
      { id: 2, quality: 'HI_RES', explicit: false },
      { id: 3, quality: 'LOSSLESS', explicit: false },
      { id: 4, quality: 'HIGH', explicit: true },
      { id: 5, quality: 'UNKNOWN', explicit: null, atmos: true },
    ];

    expect(filterTidalAlbums(albums, 'all', 'all')).toEqual(albums);
    expect(filterTidalAlbums(albums, 'max', 'all').map(album => album.id)).toEqual([1, 2]);
    expect(filterTidalAlbums(albums, 'lossless', 'all').map(album => album.id)).toEqual([3]);
    expect(filterTidalAlbums(albums, 'lossless', 'clean').map(album => album.id)).toEqual([3]);
    expect(filterTidalAlbums(albums, 'all', 'clean').map(album => album.id)).toEqual([2, 3]);
    expect(filterTidalAlbums(albums, 'high', 'explicit').map(album => album.id)).toEqual([4]);
    expect(filterTidalAlbums(albums, 'max', 'all').some(album => album.id === 5)).toBe(false);
    expect(filterTidalAlbums([{ id: 6, quality: 'MAX', explicit: false }], 'max', 'all')).toEqual([]);
    expect(filterTidalAlbums([{ id: 7, quality: 'HIGH', explicit: 'true' }], 'all', 'explicit')).toEqual([]);
  });
});

function loadArtistTile() {
  const helperSource = viewsSource.match(
    /function _artistTile\(artist, hero\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('artist tile helper not found');
  return new Function(
    'h',
    'textEl',
    'navigate',
    'a11yClick',
    'fetch',
    `${helperSource[0]}\nreturn _artistTile;`,
  )(
    (tag, props = {}, ...children) => {
      const node = {
        tag,
        ...props,
        children: [],
        appendChild(child) { this.children.push(child); return child; },
        addEventListener() {},
        textContent: props.textContent || '',
      };
      children.forEach(child => node.appendChild(child));
      return node;
    },
    (tag, value, className) => ({ tag, textContent: value, className, children: [] }),
    () => {},
    () => {},
    () => Promise.resolve({ json: async () => ({}) }),
  );
}

describe('artist album count copy', () => {
  test('hero tile singularizes one album', () => {
    const tile = loadArtistTile()({ name: 'Marlo, VINCE', play_count: 4, album_count: 1, track_count: 9 }, true);
    const text = JSON.stringify(tile);
    expect(text).toContain('1 album');
    expect(text).not.toContain('1 albums');
  });

  test('hero tile keeps plural albums', () => {
    const tile = loadArtistTile()({ name: 'Artist', play_count: 4, album_count: 2, track_count: 9 }, true);
    expect(JSON.stringify(tile)).toContain('2 albums');
  });
});

describe('local album detail cover fetch', () => {
  test('skips artist albums when prefetched data already has cover_url', () => {
    const coverBlock = viewsSource
      .split('async function renderLocalAlbumDetail(container, artistName, albumName, prefetchedData) {')[1]
      ?.split('// Album header')[0];
    if (!coverBlock) throw new Error('album detail cover block not found');
    expect(coverBlock).toMatch(/prefetchedData(?: &&|\.)cover_url|'cover_url' in prefetchedData/);
    expect(coverBlock).toMatch(/if \(!coverUrl\b/);
  });
});

describe('artist and album loading state', () => {
  test('artist gallery uses a visible loading hint instead of skeleton-row', () => {
    const gallery = viewsSource
      .split('async function renderArtistGallery(')[1]
      ?.split('// ---- LOCAL ALBUM DETAIL')[0];
    if (!gallery) throw new Error('artist gallery not found');
    expect(gallery).not.toContain('skeleton-row');
    expect(gallery).toMatch(/Loading albums|home-loading-hint|skeleton-track/);
  });

  test('artist gallery is hybrid local plus Tidal, not library-only', () => {
    const gallery = artistGallerySource();
    expect(gallery).toContain('/library/artist/');
    expect(gallery).toMatch(/\/artists\/|tidalArtistId/);
    const results = viewsSource
      .split('function renderSearchResults(')[1]
      ?.split('function _trackKey(')[0] || '';
    expect(results).toContain('buildArtistView(item.name, item.id)');
  });

  test('recent-search chips give query text a truncating class', () => {
    const recent = viewsSource
      .split('function _renderRecentSearches(')[1]
      ?.split('function _filterTidalAlbums(')[0] || '';
    expect(recent).toContain('recent-chip-query');
    expect(recent).toContain('recent-chip-x');
    expect(recent).toContain('recent-chip-type');
  });

  test('local-empty plus Tidal-pending keeps the skeleton', () => {
    const search = viewsSource
      .split('async function doSearch(resultsArea) {')[1]
      ?.split('function renderTidalSearchAuthPanel(')[0] || '';
    expect(search).toContain('_searchStillWaitingForTidal');
    expect(search).toContain('renderSearchSkeleton(resultsArea)');
    expect(search).toContain('tidalSettled');

    const helperStart = viewsSource.indexOf('function _searchStillWaitingForTidal(');
    expect(helperStart).toBeGreaterThan(-1);
    const helperBody = viewsSource.slice(helperStart).split('\nfunction ')[0];
    const waiting = new Function(`${helperBody}\nreturn _searchStillWaitingForTidal;`)();
    expect(waiting(null, 'tracks', false, false)).toBe(true);
    expect(waiting({ tracks: [] }, 'tracks', false, false)).toBe(true);
    expect(waiting({ tracks: [{ id: 1 }] }, 'tracks', false, false)).toBe(false);
    expect(waiting({ tracks: [] }, 'tracks', true, false)).toBe(false);
    expect(waiting({ tracks: [] }, 'tracks', false, true)).toBe(false);
  });

  test('album search does not skip the local/Tidal divider', () => {
    const source = viewsSource
      .split('function renderUnifiedSearchResults(')[1]
      ?.split('function renderSearchResults(')[0] || '';
    expect(source).toContain("className: 'search-divider'");
    expect(source).not.toContain("type !== 'albums' && localItems.length > 0");
    expect(source).toMatch(/localItems\.length > 0 && [\s\S]*tidal/);
  });

  test('album detail uses a visible loading hint instead of skeleton-row', () => {
    const detail = viewsSource
      .split('async function renderLocalAlbumDetail(container, artistName, albumName, prefetchedData) {')[1]
      ?.split('\nasync function ')[0];
    if (!detail) throw new Error('album detail not found');
    expect(detail).not.toContain('skeleton-row');
    expect(detail).toMatch(/Loading tracks|home-loading-hint|skeleton-track/);
  });
});

function loadRecentAlbumsExpanded(fetchPage) {
  const functionBody = viewsSource
    .split('async function loadLibraryRecentAlbumsExpanded(resultsArea, append) {')[1]
    ?.split('\nfunction renderLibrary(container) {')[0];
  if (!functionBody) throw new Error('recent albums loader not found');

  function element(tag) {
    return {
      tag,
      children: [],
      style: {},
      classList: {
        add() {},
        remove() {},
        contains() { return false; },
      },
      appendChild(child) { this.children.push(child); return child; },
      remove() {},
      querySelector(selector) {
        return this.children.find(child =>
          selector.split('.').every(part => !part || (child.className || '').split(/\s+/).includes(part))
        ) || null;
      },
      set textContent(value) { this._text = String(value); this.children = []; },
      get textContent() {
        return (this._text || '') + this.children.map(child => child.textContent).join('');
      },
    };
  }
  const h = (tag, props = {}, ...children) => {
    const node = element(tag);
    Object.assign(node, props);
    children.forEach(child => child && node.appendChild(child));
    return node;
  };
  const textEl = (tag, value, className) => h(tag, { textContent: value, className });
  const renderRecentAlbumRow = (album) => textEl('div', album.name || 'album', 'recent-album-row');

  return new Function(
    'loadLibraryRecentAlbumsPage',
    'LIBRARY_PAGE_SIZE',
    'h',
    'textEl',
    'renderRecentAlbumRow',
    '_recentTimeGroup',
    'toast',
    'document',
    `let libraryOffset = 0;
     let libraryTotal = 0;
     async function loadLibraryRecentAlbumsExpanded(resultsArea, append) {${functionBody}
     return loadLibraryRecentAlbumsExpanded;`,
  )(
    fetchPage,
    50,
    h,
    textEl,
    renderRecentAlbumRow,
    () => 'Today',
    () => {},
    { getElementById() { return null; } },
  );
}

describe('recently added loading state', () => {
  test('paints a home-loading-hint before the recent-albums request resolves', async () => {
    const source = viewsSource
      .split('async function loadLibraryRecentAlbumsExpanded(resultsArea, append) {')[1]
      ?.split('\nfunction renderLibrary(container) {')[0];
    if (!source) throw new Error('recent albums loader not found');
    const beforeAwait = source.split('await loadLibraryRecentAlbumsPage')[0];
    expect(beforeAwait).toContain('home-loading-hint');
    expect(beforeAwait).toMatch(/Loading albums/);
    expect(source).not.toContain('skeleton-row');

    let resolvePage;
    const pendingPage = new Promise(resolve => { resolvePage = resolve; });
    const load = loadRecentAlbumsExpanded(() => pendingPage);
    const resultsArea = {
      children: [],
      firstChild: null,
      appendChild(child) {
        this.children.push(child);
        this.firstChild = this.children[0];
        return child;
      },
      removeChild(child) {
        this.children = this.children.filter(item => item !== child);
        this.firstChild = this.children[0] || null;
        return child;
      },
      querySelector() { return null; },
      get textContent() { return this.children.map(child => child.textContent).join(''); },
    };

    const pending = load(resultsArea, false);
    expect(resultsArea.textContent).toContain('Loading albums');
    expect(resultsArea.children.some(child => child.className === 'home-loading-hint')).toBe(true);

    resolvePage({ albums: [{ name: 'Once More', artist: 'Marlo, VINCE', track_count: 9, recent_at: 1 }], total: 1 });
    await pending;
    expect(resultsArea.textContent).not.toContain('Loading albums');
    expect(resultsArea.textContent).toContain('Once More');
  });

  test('replaces the hint with an error state when recent albums fail', async () => {
    const load = loadRecentAlbumsExpanded(async () => { throw new Error('HTTP 500'); });
    const resultsArea = {
      children: [],
      firstChild: null,
      appendChild(child) {
        this.children.push(child);
        this.firstChild = this.children[0];
        return child;
      },
      removeChild(child) {
        this.children = this.children.filter(item => item !== child);
        this.firstChild = this.children[0] || null;
        return child;
      },
      querySelector() { return null; },
      get textContent() { return this.children.map(child => child.textContent).join(''); },
    };

    await load(resultsArea, false);

    expect(resultsArea.textContent).toContain('Could not load recently added albums');
    expect(resultsArea.textContent).toContain('HTTP 500');
    expect(resultsArea.textContent).not.toContain('Loading albums');
    expect(resultsArea.children.some(child => child.className === 'empty-state')).toBe(true);
  });
});

function searchCardElement(tag) {
  return {
    tag,
    children: [],
    style: {},
    className: '',
    alt: '',
    src: '',
    appendChild(child) { this.children.push(child); return child; },
    addEventListener() {},
    set textContent(value) { this._text = String(value); this.children = []; },
    get textContent() {
      return (this._text || '') + this.children.map(child => child.textContent).join('');
    },
  };
}

function searchCardH(tag, props = {}, ...children) {
  const node = searchCardElement(tag);
  Object.assign(node, props);
  children.forEach(child => child && node.appendChild(child));
  return node;
}

function searchCardTextEl(tag, value, className) {
  return searchCardH(tag, { textContent: value, className });
}

function walkSearchNode(node, visit) {
  if (!node || typeof node !== 'object') return;
  visit(node);
  (node.children || []).forEach(child => walkSearchNode(child, visit));
}

function findSearchNodes(root, predicate) {
  const matches = [];
  walkSearchNode(root, node => { if (predicate(node)) matches.push(node); });
  return matches;
}

function loadSearchResultsRenderer(searchType) {
  const functionBody = viewsSource
    .split('function renderSearchResults(container, data, showHeader = true) {')[1]
    ?.split('\nfunction _trackKey(')[0];
  if (!functionBody) throw new Error('renderSearchResults not found');

  return new Function(
    'state',
    'h',
    'textEl',
    'artGradient',
    'a11yClick',
    'navigateAlbum',
    'navigate',
    'loadPlaylistTracks',
    `function renderSearchResults(container, data, showHeader = true) {${functionBody}
     return renderSearchResults;`,
  )(
    { searchType },
    searchCardH,
    searchCardTextEl,
    () => 'gradient',
    () => {},
    () => {},
    () => {},
    () => {},
  );
}

function loadLocalArtistSearchRenderer() {
  const block = viewsSource.match(
    /\} else if \(type === 'artists'\) \{[\s\S]*?container\.appendChild\(grid\);\n    \}/,
  );
  if (!block) throw new Error('local artist search cards not found');
  const body = block[0]
    .replace("} else if (type === 'artists') {", '')
    .replace(/\n    \}$/, '');
  return new Function(
    'h',
    'textEl',
    'artGradient',
    'a11yClick',
    'navigate',
    'localItems',
    'container',
    body,
  );
}

function renderSearchContainer() {
  return {
    children: [],
    get firstChild() { return this.children[0] || null; },
    removeChild(child) {
      this.children = this.children.filter(item => item !== child);
      return child;
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
  };
}

describe('artist search card captions', () => {
  test('Tidal artist tiles show the name as visible title text and img alt', () => {
    const renderSearchResults = loadSearchResultsRenderer('artists');
    const container = renderSearchContainer();
    const name = 'Example Artist (Jane Doe)';

    renderSearchResults(container, {
      artists: [{ id: 1, name, cover_url: 'https://example.test/tetrarch.jpg', roles: 'Artist' }],
    }, false);

    const titles = findSearchNodes(container, node => node.className === 'album-card-title');
    const images = findSearchNodes(container, node => node.tag === 'img');
    expect(titles.map(node => node.textContent)).toEqual([name]);
    expect(images.map(node => node.alt)).toEqual([name]);
    expect(container.children.map(child => child.textContent).join('')).toContain(name);
  });

  test('local artist tiles show the name as visible title text', () => {
    const renderLocalArtists = loadLocalArtistSearchRenderer();
    const container = renderSearchContainer();
    const name = 'Example Artist (Jane Doe)';

    renderLocalArtists(
      searchCardH,
      searchCardTextEl,
      () => 'gradient',
      () => {},
      () => {},
      [{ name, cover_url: '/library/cover/1', track_count: 12 }],
      container,
    );

    const titles = findSearchNodes(container, node => node.className === 'album-card-title');
    const images = findSearchNodes(container, node => node.tag === 'img');
    expect(titles.map(node => node.textContent)).toEqual([name]);
    expect(images.map(node => node.alt)).toEqual([name]);
    expect(container.children[0].textContent).toContain(name);
  });

  test('album and playlist search cards keep a visible title', () => {
    const albums = loadSearchResultsRenderer('albums');
    const playlists = loadSearchResultsRenderer('playlists');
    const albumContainer = renderSearchContainer();
    const playlistContainer = renderSearchContainer();

    albums(albumContainer, {
      albums: [{
        id: 9,
        name: 'Unstable',
        artist: 'Ironvale',
        cover_url: 'https://example.test/u.jpg',
        quality: 'LOSSLESS',
      }],
    }, false);
    playlists(playlistContainer, {
      playlists: [{
        id: 3,
        name: 'Metal Mix',
        cover_url: 'https://example.test/p.jpg',
        num_tracks: 20,
      }],
    }, false);

    expect(
      findSearchNodes(albumContainer, node => node.className === 'album-card-title')
        .map(node => node.textContent),
    ).toEqual(['Unstable']);
    expect(
      findSearchNodes(playlistContainer, node => node.className === 'album-card-title')
        .map(node => node.textContent),
    ).toEqual(['Metal Mix']);
  });

  test('card CSS does not stretch cover art over the caption', () => {
    const css = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/style.css'),
      'utf8',
    );
    const rule = (selector) => {
      const matches = [...css.matchAll(new RegExp(
        `^${selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')} \\{([^}]*)\\}`,
        'gm',
      ))];
      return matches.map(match => match[1]);
    };

    expect(rule('.album-card-art').some(body => body.includes('height: 100%'))).toBe(false);
    expect(rule('.album-card-art').some(body => body.includes('aspect-ratio: 1'))).toBe(true);
    expect(rule('.album-card-art-wrap .album-card-art').some(body =>
      body.includes('height: 100%') && body.includes('object-fit: cover'),
    )).toBe(true);
    expect(rule('.album-grid').some(body => body.includes('align-items: start'))).toBe(true);
    expect(rule('.album-gallery').some(body => body.includes('align-items: start'))).toBe(true);
  });
});

function loadUnifiedSearchRenderer(searchType) {
  const functionBody = viewsSource
    .split('function renderUnifiedSearchResults(container, localData, tidalData, tidalAuthRequired) {')[1]
    ?.split('\nfunction renderSearchResults(')[0];
  if (!functionBody) throw new Error('renderUnifiedSearchResults not found');
  const renderSearchResults = loadSearchResultsRenderer(searchType);
  return new Function(
    'state',
    'h',
    'textEl',
    'artGradient',
    'a11yClick',
    'navigate',
    'buildLocalReleaseView',
    'buildLocalAlbumView',
    'buildArtistView',
    '_appendGroupingBadge',
    '_filterTidalAlbums',
    'renderSearchResults',
    'renderTidalSearchAuthPanel',
    `function renderUnifiedSearchResults(container, localData, tidalData, tidalAuthRequired) {${functionBody}
     return renderUnifiedSearchResults;`,
  )(
    {
      searchType,
      albumQualityFilter: 'all',
      albumRatingFilter: 'all',
    },
    searchCardH,
    searchCardTextEl,
    () => 'gradient',
    () => {},
    () => {},
    () => 'local-release',
    () => 'local-album',
    () => 'artist',
    () => {},
    (items) => items,
    renderSearchResults,
    () => {},
  );
}

describe('unified album search sections', () => {
  test('separates the local gallery from the Tidal Albums header', () => {
    const render = loadUnifiedSearchRenderer('albums');
    const container = renderSearchContainer();
    const tidalAlbums = Array.from({ length: 50 }, (_, i) => ({
      id: i + 1,
      name: 'Album ' + i,
      artist: 'Tidal Artist',
    }));

    render(
      container,
      { albums: [{ id: 'local-1', name: 'Los Grandes Del Vallenato', artist: 'Various Artists' }] },
      { albums: tidalAlbums },
      false,
    );

    const classes = container.children.map(child => child.className);
    const galleryAt = classes.indexOf('album-gallery');
    const dividerAt = classes.indexOf('search-divider');
    const headers = container.children.filter(child => child.className === 'results-header');

    expect(galleryAt).toBeGreaterThan(-1);
    expect(dividerAt).toBeGreaterThan(galleryAt);
    expect(headers).toHaveLength(2);
    expect(headers[0].textContent).toContain('Your Library');
    expect(headers[0].textContent).toContain('1 result');
    expect(headers[0].textContent).not.toContain('1 results');
    expect(headers[1].textContent).toContain('Tidal Albums');
    expect(headers[1].textContent).toContain('50 albums');
    expect(container.children.indexOf(headers[1])).toBeGreaterThan(dividerAt);
  });

  test('search result headers vertically center the count with the title', () => {
    const css = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/style.css'),
      'utf8',
    );
    const headerRules = [...css.matchAll(/^\.results-header \{([^}]*)\}/gm)].map(match => match[1]);
    expect(headerRules.some(body => body.includes('align-items: center'))).toBe(true);
    expect(headerRules.some(body => body.includes('align-items: baseline'))).toBe(false);
    const galleryBreak = [...css.matchAll(/^\.album-gallery \+ \.search-divider \{([^}]*)\}/gm)]
      .map(match => match[1]);
    expect(galleryBreak.some(body => /padding-top:\s*\d+px/.test(body))).toBe(true);
  });
});

function loadNavStackHelpers() {
  const start = viewsSource.indexOf('// ---- NAV STACK ----');
  const end = viewsSource.indexOf('// ---- /NAV STACK ----');
  const block = start >= 0 && end > start ? viewsSource.slice(start, end) : '';
  if (!block.includes('function _isTopLevelView')) {
    throw new Error('nav stack helpers not found');
  }
  return new Function(
    `${block}\nreturn {\n  _isTopLevelView, _isDrillInView, _shouldShowNavBack,\n  _snapshotOutgoing, _pushNav, _popNav, _restoreLibrary,\n  _navMode, _hashchangeNavOpts, _appScrollEl,\n};`,
  )();
}

function artistGallerySource() {
  return viewsSource
    .split('async function renderArtistGallery(')[1]
    ?.split('// ---- LOCAL ALBUM DETAIL')[0] || '';
}

function localAlbumDetailSource() {
  return viewsSource
    .split('async function renderLocalAlbumDetail(container, artistName, albumName, prefetchedData) {')[1]
    ?.split('\nasync function ')[0] || '';
}

function tidalAlbumDetailSource() {
  return viewsSource
    .split('async function renderAlbumDetail(container, albumId) {')[1]
    ?.split('\nfunction ')[0] || '';
}

function libraryMountSource() {
  return viewsSource
    .split('function renderLibrary(container) {')[1]
    ?.split('\nasync function _showDuplicatePreview')[0] || '';
}

function duplicatePreviewSource() {
  return viewsSource
    .split('async function _showDuplicatePreview(container) {')[1]
    ?.split('\nfunction _navText(')[0] || '';
}

function djaiSource() {
  return viewsSource
    .split('function renderDjai(container) {')[1]
    ?.split('\n// ---- LIBRARY VIEW ----')[0] || '';
}

function settingsSource() {
  return viewsSource
    .split('const sections = [')[1]
    ?.split('sections.forEach(section =>')[0] || '';
}

describe('DJAI edition advice module', () => {
  test('Edition advice is a DJAI module card, not a Settings toggle', () => {
    const djai = djaiSource();
    const settings = settingsSource();
    expect(djai).toContain("Edition advice (Jev)");
    expect(djai).toContain('djai-edition-card');
    expect(djai).toContain("saveSetting('edition_advice_enabled'");
    expect(djai).toContain('edition_scorer_status');
    expect(djai).toContain('Missing binary');
    expect(djai).toContain('djai-edition-advice.md');
    expect(djai).toContain('Edition advice guide');
    expect(djai).toContain('djai-modules.md');
    expect(djai).toContain('DJAI modules overview');
    expect(djai).toContain('AI can make mistakes; verify before Clean Up.');
    expect(djai).toContain('DJAI modules that use AI can make mistakes.');
    expect(djai).not.toMatch(/TYPESAFE_API_KEY|api key/i);
    expect(djai).not.toMatch(/safe to delete/i);
    expect(settings).toContain("key: 'skip_duplicate_isrc'");
    expect(settings).not.toContain("key: 'edition_advice_enabled'");
  });
});

describe('listening insights start date setting', () => {
  test('Settings view has a Count listening since date field', () => {
    const settings = settingsSource();
    expect(settings).toContain("key: 'insights_since'");
    expect(settings).toContain("label: 'Count listening since'");
    expect(settings).toContain("type: 'date'");
    expect(viewsSource).toContain("field.type === 'date'");
  });
});

function loadEditionAdviceHelpers() {
  const start = viewsSource.indexOf('function _mayAutoActEdition');
  const end = viewsSource.indexOf('async function _revealPath');
  return new Function(
    `${viewsSource.slice(start, end)}\nreturn { _mayAutoActEdition, _editionDefaultChecked, _editionAdviceChecked, _editionInitChecked, _syncEditionChecks };`
  )();
}

describe('duplicate preview', () => {
  test('shows a truncated note and does not add a second clean route', () => {
    const source = duplicatePreviewSource();
    expect(source).toContain("data.truncated");
    expect(source).toContain("Showing the first ");
    expect(source).toContain("api('/duplicates/preview')");
    expect(source).toContain("api('/duplicates/clean'");
    expect(source.match(/api\('\/duplicates\/clean'/g) || []).toHaveLength(1);
    expect(source).toContain("api('/duplicates/score'");
    expect(source).toContain('_revealPath');
    expect(source).toContain('Reveal in Finder');
    expect(source).toContain('AI can make mistakes; verify before Clean Up.');
    expect(source).toMatch(/Score/);
    expect(source).toMatch(/Re-score/);
    expect(source).not.toMatch(/safe to delete/i);
  });

  test('auto-checks only per-extra actable advice, never the group chip', () => {
    const source = duplicatePreviewSource();
    expect(source).toContain('_editionInitChecked(g.status, d.edition_advice)');
    expect(source).not.toContain('_editionDefaultChecked(g.status, chip && chip.relation');
    expect(source).toContain('_syncEditionChecks(extraChecks, pairByPath, card)');
    const {
      _editionDefaultChecked,
      _editionAdviceChecked,
      _editionInitChecked,
      _syncEditionChecks,
    } = loadEditionAdviceHelpers();
    const chip = { relation: 'layout_twin_extra', confidence: 0.99 };
    expect(_editionAdviceChecked(undefined)).toBe(false);
    expect(_editionAdviceChecked({ relation: chip.relation, confidence: chip.confidence })).toBe(true);
    expect(_editionAdviceChecked({ relation: null, confidence: null })).toBe(false);
    expect(_editionAdviceChecked({ error: 'missing', relation: 'layout_twin_extra', confidence: 0.99 })).toBe(false);
    expect(_editionDefaultChecked('auto', 'keep_both_editions', 0.99)).toBe(false);
    expect(_editionDefaultChecked('auto', null, null)).toBe(false);
    expect(_editionDefaultChecked('uncertain', 'true_duplicate_candidate', 0.95)).toBe(true);
    expect(_editionInitChecked('auto', null)).toBe(true);
    expect(_editionInitChecked('auto', { relation: null, confidence: null })).toBe(true);
    expect(_editionInitChecked('auto', { relation: 'keep_both_editions', confidence: 0.99 })).toBe(false);
    expect(_editionInitChecked('auto', { error: 'missing' })).toBe(false);
    expect(_editionInitChecked('uncertain', null)).toBe(false);
    expect(_editionInitChecked('uncertain', { relation: 'true_duplicate_candidate', confidence: 0.95 })).toBe(true);

    const scored = { _path: '/scored.flac', _groupCard: 'auto', checked: false };
    const unscored = { _path: '/unscored.flac', _groupCard: 'auto', checked: true };
    const otherCard = { _path: '/other.flac', _groupCard: 'uncertain', checked: true };
    _syncEditionChecks(
      [scored, unscored, otherCard],
      {
        '/scored.flac': { relation: 'layout_twin_extra', confidence: 0.97 },
      },
      'auto',
    );
    expect(scored.checked).toBe(true);
    expect(unscored.checked).toBe(false);
    expect(otherCard.checked).toBe(true);
  });
});

describe('navigation stack', () => {
  test('back from a Plays album restores library sort, query, and scroll', () => {
    const nav = loadNavStackHelpers();
    const stack = [];
    const library = { librarySort: 'plays', libraryQuery: 'tetrarch' };
    const outgoing = nav._snapshotOutgoing('library', library.librarySort, library.libraryQuery, 240);

    expect(nav._navMode({})).toBe('push');
    nav._pushNav(stack, outgoing);
    expect(stack).toHaveLength(1);

    library.librarySort = 'artist';
    library.libraryQuery = '';
    const restored = nav._popNav(stack);
    nav._restoreLibrary(restored, library);

    expect(nav._navMode({ back: true })).toBe('back');
    expect(restored.view).toBe('library');
    expect(library.librarySort).toBe('plays');
    expect(library.libraryQuery).toBe('tetrarch');
    expect(restored.scrollY).toBe(240);
    expect(stack).toHaveLength(0);
  });

  test('top-level views do not show the back control', () => {
    const nav = loadNavStackHelpers();
    const topLevel = [
      'home', 'search', 'library', 'recent', 'playlists', 'favorites',
      'downloads', 'settings', 'djai', 'upgrades', 'recent-added',
    ];

    topLevel.forEach(view => {
      expect(nav._isTopLevelView(view)).toBe(true);
      expect(nav._isDrillInView(view)).toBe(false);
      expect(nav._shouldShowNavBack(view, 0)).toBe(false);
      expect(nav._shouldShowNavBack(view, 2)).toBe(false);
    });
    expect(nav._shouldShowNavBack('localalbum:A:B', 0)).toBe(false);
  });

  test('drill-in with a non-empty stack shows the back control', () => {
    const nav = loadNavStackHelpers();
    ['artist:Ironvale', 'localalbum:Ironvale:Unstable', 'localrelease:abc123', 'album:99', 'playlist:pl-80'].forEach(view => {
      expect(nav._isDrillInView(view)).toBe(true);
      expect(nav._isTopLevelView(view)).toBe(false);
      expect(nav._shouldShowNavBack(view, 1)).toBe(true);
    });

    expect(artistGallerySource()).toContain('_navBackControl()');
    expect(localAlbumDetailSource()).toContain('_navBackControl()');
    expect(tidalAlbumDetailSource()).toContain('_navBackControl()');
    expect(viewsSource).toContain("className: 'nav-back'");
    expect(viewsSource).toContain("aria-label', 'Back'");
  });

  test('sidebar jump to library clears the stack instead of walking artist then album', () => {
    const nav = loadNavStackHelpers();
    const stack = [];
    nav._pushNav(stack, nav._snapshotOutgoing('home', 'artist', '', 0));
    nav._pushNav(stack, nav._snapshotOutgoing('artist:Ironvale', 'artist', '', 0));
    expect(stack.map(entry => entry.view)).toEqual(['home', 'artist:Ironvale']);

    expect(nav._navMode({ jump: true })).toBe('jump');
    expect(nav._navMode({ replace: true })).toBe('jump');
    stack.length = 0;
    expect(stack).toEqual([]);
    expect(nav._shouldShowNavBack('library', stack.length)).toBe(false);

    expect(viewsSource).toMatch(/n\.addEventListener\('click', \(\) => navigate\(n\.dataset\.view,\s*\{\s*jump:\s*true\s*\}\)\)/);
    expect(viewsSource).toMatch(/navigate\('library',\s*\{\s*jump:\s*true\s*\}\)/);
    expect(viewsSource).toContain('function navigate(view, opts)');
  });

  test('Home → artist → album pops album, then artist, then home', () => {
    const nav = loadNavStackHelpers();
    const stack = [];
    nav._pushNav(stack, nav._snapshotOutgoing('home', 'artist', '', 0));
    nav._pushNav(stack, nav._snapshotOutgoing('artist:Ironvale', 'artist', '', 12));

    const fromAlbum = nav._popNav(stack);
    expect(fromAlbum.view).toBe('artist:Ironvale');
    expect(nav._shouldShowNavBack(fromAlbum.view, stack.length)).toBe(true);

    const fromArtist = nav._popNav(stack);
    expect(fromArtist.view).toBe('home');
    expect(nav._shouldShowNavBack(fromArtist.view, stack.length)).toBe(false);
    expect(stack).toHaveLength(0);
  });

  test('hashchange pops when it matches the previous stack entry, otherwise jumps', () => {
    const nav = loadNavStackHelpers();
    expect(nav._hashchangeNavOpts('library', 'library', 'library')).toBe(null);
    expect(nav._hashchangeNavOpts('library', 'localalbum:A:B', 'library')).toEqual({ back: true });
    expect(nav._hashchangeNavOpts('search', 'localalbum:A:B', 'library')).toEqual({ jump: true });
  });

  test('library remount keeps the current sort and query instead of wiping search', () => {
    const mount = libraryMountSource();
    expect(mount).toBeTruthy();
    expect(mount).not.toMatch(/^\s*libraryQuery = '';/m);
    expect(mount).toContain('loadLibraryAlbums(resultsArea, libraryQuery, 0)');
    expect(mount).toContain('loadLibraryArtistGrouped(resultsArea, libraryQuery, 0)');
  });
});

function clickableNode(tag) {
  const listeners = {};
  const node = {
    tag,
    className: '',
    children: [],
    parentNode: null,
    style: {},
    dataset: {},
    attributes: {},
    _focused: false,
    listeners,
    classList: null,
    appendChild(child) {
      child.parentNode = node;
      node.children.push(child);
      return child;
    },
    removeChild(child) {
      node.children = node.children.filter(existing => existing !== child);
      child.parentNode = null;
      return child;
    },
    remove() {
      if (node.parentNode) node.parentNode.removeChild(node);
    },
    querySelector(selector) {
      return node.querySelectorAll(selector)[0] || null;
    },
    querySelectorAll(selector) {
      const wanted = selector.startsWith('.') ? selector.slice(1) : selector;
      const matches = [];
      const visit = (child) => {
        const classes = String(child.className || '').split(/\s+/);
        if (classes.includes(wanted) || child.id === wanted || child.tag === wanted) {
          matches.push(child);
        }
        (child.children || []).forEach(visit);
      };
      node.children.forEach(visit);
      return matches;
    },
    addEventListener(type, listener) {
      listeners[type] = listeners[type] || [];
      listeners[type].push(listener);
    },
    removeEventListener(type, listener) {
      listeners[type] = (listeners[type] || []).filter(fn => fn !== listener);
    },
    dispatchEvent(event) {
      (listeners[event.type] || []).forEach(fn => fn(event));
    },
    click() {
      node.dispatchEvent({
        type: 'click',
        target: node,
        currentTarget: node,
        stopPropagation() {},
        preventDefault() {},
      });
    },
    setAttribute(name, value) { node.attributes[name] = value; },
    getAttribute(name) { return node.attributes[name]; },
    closest(selector) {
      const wanted = selector.startsWith('.') ? selector.slice(1) : selector;
      let current = node;
      while (current) {
        const classes = String(current.className || '').split(/\s+/);
        if (classes.includes(wanted) || current.tag === wanted) return current;
        current = current.parentNode;
      }
      return null;
    },
    set textContent(value) { this._text = String(value); this.children = []; },
    get textContent() {
      return (this._text || '') + node.children.map(child => child.textContent).join('');
    },
    get firstChild() { return node.children[0] || null; },
    focus() { node._focused = true; },
  };
  node.classList = classListFor(node);
  return node;
}

function clickableH(tag, props = {}, ...children) {
  const node = clickableNode(tag);
  Object.assign(node, props);
  if (!node.classList || typeof node.classList.add !== 'function') {
    node.classList = classListFor(node);
  }
  children.forEach(child => child && node.appendChild(child));
  return node;
}

function clickableTextEl(tag, value, className) {
  return clickableH(tag, { textContent: value, className });
}

function loadHomeInsightFan(options = {}) {
  const start = viewsSource.indexOf('// ---- HOME INSIGHT FAN ----');
  const end = viewsSource.indexOf('// ---- HOME INSIGHT FAN END ----');
  if (start < 0 || end < start) throw new Error('home insight fan block not found');
  const block = viewsSource.slice(start, end);
  const host = options.host || clickableNode('main');
  host.className = 'main';
  const docListeners = {};
  const documentMock = {
    body: host,
    querySelector(selector) {
      if (selector === '.main') return host;
      return host.querySelector(selector);
    },
    querySelectorAll(selector) {
      return host.querySelectorAll(selector);
    },
    addEventListener(type, listener) {
      docListeners[type] = docListeners[type] || [];
      docListeners[type].push(listener);
    },
    removeEventListener(type, listener) {
      docListeners[type] = (docListeners[type] || []).filter(fn => fn !== listener);
    },
    dispatchKey(key) {
      const event = { key, prevented: false, preventDefault() { event.prevented = true; } };
      (docListeners.keydown || []).forEach(fn => fn(event));
      return event;
    },
  };
  const viewportWidth = options.viewportWidth || 1280;
  const matchMedia = (query) => {
    const q = String(query);
    if (q.includes('prefers-reduced-motion')) return { matches: Boolean(options.reducedMotion) };
    if (q.includes('max-width: 900px')) return { matches: viewportWidth <= 900 };
    return { matches: false };
  };
  const apiCalls = [];
  const apiImpl = options.api || (async () => ({ cards: options.cards || [] }));
  const api = async (path) => {
    apiCalls.push(path);
    return apiImpl(path);
  };
  const played = [];
  const startPlaybackFromList = (track, tracks, source) => {
    played.push({ track, tracks, source });
  };
  const loaded = new Function(
    'h',
    'textEl',
    'document',
    'window',
    'a11yClick',
    'api',
    'startPlaybackFromList',
    `${block}\nreturn { _homeFanLayout, _homePrefersReducedMotion, _bindHomeDataFan, _openHomeInsightFan, _closeHomeInsightFan, _cycleHomeInsightFan };`,
  )(
    clickableH,
    clickableTextEl,
    documentMock,
    { matchMedia, requestAnimationFrame: (fn) => fn(0) },
    (el) => { el.setAttribute('tabindex', '0'); el.setAttribute('role', 'button'); },
    api,
    startPlaybackFromList,
  );
  loaded.dispatchKey = (key) => documentMock.dispatchKey(key);
  loaded.apiCalls = apiCalls;
  loaded.played = played;
  return loaded;
}

function fanCards() {
  const clockChart = Array.from({ length: 24 }, (_, hour) => ({
    label: hour === 0 ? '12 am' : hour === 12 ? 'noon' : hour < 12 ? hour + ' am' : (hour - 12) + ' pm',
    value: hour >= 10 && hour <= 15 ? 25 : 3,
  }));
  return [
    {
      id: 'your_eras',
      title: 'Your eras',
      headline: 'You moved from Artist One to Artist Two',
      body: "Top artist each month: Nov '26 Artist One, Dec '26 Artist Two",
      chart: [{ label: "Nov '26", value: 20 }, { label: "Dec '26", value: 22 }],
      action: { label: 'Play Artist Two', tracks: [{ path: '/music/artist-two/song.flac', name: 'Song Two', artist: 'Artist Two' }] },
    },
    {
      id: 'your_clock',
      title: 'Your clock',
      headline: 'You are a midday listener',
      body: '58% of your plays start between 10 am and 4 pm. 1 pm is your peak hour.',
      chart: clockChart,
      action: { label: 'Play your midday mix', tracks: [{ path: '/music/midday.flac', name: 'Midday Song', artist: 'Artist One' }] },
    },
    {
      id: 'never_played',
      title: 'Never played',
      headline: '12 tracks by Artist Three, zero plays',
      body: 'You own 2 of their albums and have not played one here.\nAlso waiting:\nArtist Four, 11 tracks\nArtist Five, 10 tracks',
      action: { label: 'Play Artist Three', tracks: [{ path: '/music/artist-three/song.flac', name: 'Song Three', artist: 'Artist Three' }] },
    },
    {
      id: 'on_repeat',
      title: 'On repeat',
      headline: 'Song One — 6 plays in one day',
      body: 'Your top repeat on 1 December 2026.',
      action: { label: 'Play Song One', tracks: [{ path: '/music/repeat.flac', name: 'Song One', artist: 'Artist One' }] },
    },
    {
      id: 'new_to_you',
      title: 'New to you',
      headline: '3 artists are new to you',
      body: 'First heard in the last 90 days: Artist Six, Artist Seven, Artist Eight.',
      action: { label: 'Play Artist Six', tracks: [{ path: '/music/new.flac', name: 'New Song', artist: 'Artist Six' }] },
    },
  ];
}

describe('Home insight fan decisions', () => {
  test('opens on the preferred card and calls /home/insights on open', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards() });

    await fan._openHomeInsightFan('your_clock');

    expect(fan.apiCalls).toEqual(['/home/insights']);
    const overlay = host.querySelector('.home-fan-overlay');
    expect(overlay).toBeTruthy();
    const center = overlay.querySelector('.is-center');
    expect(center.querySelector('.home-fan-title').textContent).toBe('Your clock');
    expect(center.querySelector('.home-fan-headline').textContent).toBe('You are a midday listener');
    expect(center.querySelectorAll('.home-fan-body-line').map(node => node.textContent)).toEqual([
      '58% of your plays start between 10 am and 4 pm. 1 pm is your peak hour.',
    ]);
    expect(center.querySelectorAll('.home-fan-bar')).toHaveLength(24);
    expect(center.querySelector('.home-fan-action').textContent).toBe('▶ Play your midday mix');
    expect(overlay.querySelector('.home-fan-count').textContent).toBe('2 of 5');
    expect(overlay.querySelector('.home-fan-prev').textContent).toBe('‹ Your eras');
    expect(overlay.querySelector('.home-fan-next').textContent).toBe('Never played ›');
    expect(overlay.querySelectorAll('.home-fan-dot')).toHaveLength(0);
    expect(overlay.querySelectorAll('.home-fan-chevron')).toHaveLength(0);
  });

  test('missing preferred card opens the first card and side cards show only their title', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards() });

    await fan._openHomeInsightFan('missing_card');

    const overlay = host.querySelector('.home-fan-overlay');
    expect(overlay.querySelector('.is-center').querySelector('.home-fan-title').textContent).toBe('Your eras');
    const sides = overlay.querySelectorAll('.home-fan-card').filter(card => !card.className.split(/\s+/).includes('is-center'));
    expect(sides).toHaveLength(4);
    for (const side of sides) {
      expect(side.className.split(/\s+/)).toContain('is-side');
      expect(side.children).toHaveLength(1);
      expect(side.querySelector('.home-fan-side-title')).toBeTruthy();
      expect(side.querySelector('.home-fan-headline')).toBeNull();
      expect(side.querySelector('.home-fan-action')).toBeNull();
      expect(side.querySelector('.home-fan-chart')).toBeNull();
    }
    expect(sides.map(side => side.textContent).sort()).toEqual(['Never played', 'New to you', 'On repeat', 'Your clock']);
  });

  test('clicking a side card brings it to the center and arrow keys move the cards', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards() });
    await fan._openHomeInsightFan('your_eras');

    const side = host.querySelectorAll('.home-fan-card').find(card => card.textContent === 'Never played');
    side.click();

    expect(host.querySelector('.is-center').querySelector('.home-fan-headline').textContent).toBe('12 tracks by Artist Three, zero plays');
    expect(host.querySelector('.home-fan-count').textContent).toBe('3 of 5');

    const right = fan.dispatchKey('ArrowRight');
    expect(right.prevented).toBe(true);
    expect(host.querySelector('.home-fan-count').textContent).toBe('4 of 5');
    fan.dispatchKey('ArrowLeft');
    expect(host.querySelector('.home-fan-count').textContent).toBe('3 of 5');
  });

  test('close is an × at the top right, Escape and outside click close', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards() });

    await fan._openHomeInsightFan('your_clock');
    const close = host.querySelector('.home-fan-close');
    expect(close.textContent).toBe('×');
    expect(close['aria-label']).toBe('Close insights');
    close.click();
    expect(host.querySelectorAll('.home-fan-overlay')).toHaveLength(0);

    await fan._openHomeInsightFan('your_clock');
    fan.dispatchKey('Escape');
    expect(host.querySelectorAll('.home-fan-overlay')).toHaveLength(0);

    await fan._openHomeInsightFan('your_clock');
    host.querySelector('.home-fan-overlay').click();
    expect(host.querySelectorAll('.home-fan-overlay')).toHaveLength(0);

    const css = readFileSync(join(import.meta.dir, '../tidal_dl/gui/static/style.css'), 'utf8');
    const closeCss = cssBlock(css, '.home-fan-close');
    expect(closeCss).toMatch(/top:\s*16px/);
    expect(closeCss).toMatch(/right:\s*16px/);
  });

  test('fewer than five cards stay centered, one card shows no arrows, no cards shows the invite', async () => {
    const host = clickableNode('main');
    const three = fanCards().slice(0, 3);
    const fan = loadHomeInsightFan({ host, cards: three });
    await fan._openHomeInsightFan('your_clock');
    expect(host.querySelectorAll('.home-fan-card')).toHaveLength(3);
    expect(host.querySelector('.is-center').querySelector('.home-fan-title').textContent).toBe('Your clock');
    expect(host.querySelector('.home-fan-count').textContent).toBe('2 of 3');
    expect(host.querySelector('.home-fan-prev').textContent).toBe('‹ Your eras');
    expect(host.querySelector('.home-fan-next').textContent).toBe('Never played ›');

    const oneHost = clickableNode('main');
    const oneFan = loadHomeInsightFan({ host: oneHost, cards: fanCards().slice(0, 1) });
    await oneFan._openHomeInsightFan('your_clock');
    expect(oneHost.querySelectorAll('.home-fan-card')).toHaveLength(1);
    expect(oneHost.querySelector('.is-center')).toBeTruthy();
    expect(oneHost.querySelectorAll('.home-fan-nav')).toHaveLength(0);
    expect(oneHost.querySelector('.home-fan-count').textContent).toBe('1 of 1');

    const emptyHost = clickableNode('main');
    const emptyFan = loadHomeInsightFan({ host: emptyHost, cards: [] });
    await emptyFan._openHomeInsightFan('your_clock');
    expect(emptyHost.querySelectorAll('.home-fan-card')).toHaveLength(0);
    expect(emptyHost.querySelector('.home-fan-overlay').textContent).toContain('Play some music and this fills in.');
    expect(emptyHost.querySelectorAll('.home-fan-nav')).toHaveLength(0);
  });

  test('caps the fan at five cards', async () => {
    const host = clickableNode('main');
    const extra = {
      id: 'extra',
      title: 'Extra',
      headline: 'Should not show',
      body: 'Sixth card',
      action: { label: 'Play Extra', tracks: [{ path: '/music/extra.flac', name: 'Extra' }] },
    };
    const fan = loadHomeInsightFan({ host, cards: [...fanCards(), extra] });
    await fan._openHomeInsightFan('your_eras');
    expect(host.querySelectorAll('.home-fan-card')).toHaveLength(5);
    expect(host.querySelector('.home-fan-count').textContent).toBe('1 of 5');
  });

  test('reduced motion shows the same fan without movement', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards(), reducedMotion: true });
    await fan._openHomeInsightFan('your_clock');
    const overlay = host.querySelector('.home-fan-overlay');
    expect(overlay.className.split(/\s+/)).toContain('home-fan-reduced');
    expect(overlay.className.split(/\s+/)).not.toContain('home-fan-spring');
    expect(overlay.querySelectorAll('.home-fan-card')).toHaveLength(5);
    expect(overlay.querySelectorAll('.home-fan-spring-in')).toHaveLength(0);
    expect(overlay.querySelectorAll('.home-fan-from-right')).toHaveLength(0);
    expect(overlay.querySelectorAll('.home-fan-from-left')).toHaveLength(0);

    const motionHost = clickableNode('main');
    const motionFan = loadHomeInsightFan({ host: motionHost, cards: fanCards() });
    await motionFan._openHomeInsightFan('your_clock');
    const motionOverlay = motionHost.querySelector('.home-fan-overlay');
    expect(motionOverlay.className.split(/\s+/)).toContain('home-fan-spring');
    expect(motionOverlay.querySelectorAll('.home-fan-card')).toHaveLength(5);
    expect(motionOverlay.querySelectorAll('.home-fan-spring-in').length).toBeGreaterThan(0);

    const css = readFileSync(join(import.meta.dir, '../tidal_dl/gui/static/style.css'), 'utf8');
    const reducedCss = cssBlock(css, '.home-fan-overlay.home-fan-reduced .home-fan-card');
    expect(reducedCss).toMatch(/animation:\s*none/);
    expect(reducedCss).not.toMatch(/transform:\s*none/);
  });

  test('the action button plays the card tracks and closes the fan', async () => {
    const host = clickableNode('main');
    const cards = fanCards();
    const fan = loadHomeInsightFan({ host, cards });
    await fan._openHomeInsightFan('your_eras');

    host.querySelector('.home-fan-action').click();

    expect(fan.played).toEqual([{
      track: cards[0].action.tracks[0],
      tracks: cards[0].action.tracks,
      source: 'insight',
    }]);
    expect(host.querySelectorAll('.home-fan-overlay')).toHaveLength(0);
  });

  test('data tiles open their matching card and artist tiles still navigate', async () => {
    expect(viewsSource).toContain("_bindHomeDataFan(genreTile, 'your_eras')");
    expect(viewsSource).toContain("_bindHomeDataFan(ltTile, 'your_clock')");
    expect(viewsSource).toContain("_bindHomeDataFan(tTile, 'never_played')");
    expect(viewsSource).toContain("_bindHomeDataFan(aTile, 'never_played')");
    expect(viewsSource).toContain('_closeHomeInsightFan()');
    expect(viewsSource.split('function navigate(view, opts) {')[1].split('\nfunction ')[0]).toContain('_closeHomeInsightFan()');

    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards() });
    const dataTile = clickableH('div', { className: 'bento-tile bento-stat-tile' });
    fan._bindHomeDataFan(dataTile, 'never_played');
    dataTile.click();
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(host.querySelector('.home-fan-overlay')).toBeTruthy();
    expect(host.querySelector('.is-center').querySelector('.home-fan-title').textContent).toBe('Never played');

    const navigated = [];
    const artistTile = loadArtistTileWithClicks((view) => { navigated.push(view); });
    artistTile.click();
    expect(navigated).toEqual(['artist:' + encodeURIComponent('Ironvale')]);
    expect(viewsSource).toContain("navigate('artist:' + encodeURIComponent(artist.name))");
  });

  test('balanced offsets for two and four cards', () => {
    const fan = loadHomeInsightFan({ host: clickableNode('main'), cards: fanCards() });
    expect(fan._homeFanLayout(2, 0).map(item => item.slot)).toEqual([2, 3]);
    expect(fan._homeFanLayout(4, 0).map(item => item.slot)).toEqual([1, 2, 3, 4]);
    expect(fan._homeFanLayout(5, 0).map(item => item.slot)).toEqual([0, 1, 2, 3, 4]);
  });

  test('API failure shows an error instead of the empty-library invite', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({
      host,
      api: async () => { throw new Error('offline'); },
    });
    await fan._openHomeInsightFan('your_clock');
    const overlay = host.querySelector('.home-fan-overlay');
    expect(overlay.textContent).toContain('Could not load insights');
    expect(overlay.textContent).not.toContain('Play some music and this fills in.');
    expect(overlay.querySelectorAll('.home-fan-card')).toHaveLength(0);
  });

  test('focus moves to the new center card after a side click or nav click', async () => {
    const host = clickableNode('main');
    const fan = loadHomeInsightFan({ host, cards: fanCards() });
    await fan._openHomeInsightFan('your_eras');

    const side = host.querySelectorAll('.home-fan-card').find(card => card.textContent === 'Never played');
    side.click();
    expect(host.querySelector('.is-center')._focused).toBe(true);

    host.querySelector('.home-fan-next').click();
    expect(host.querySelector('.is-center')._focused).toBe(true);
    expect(host.querySelector('.home-fan-count').textContent).toBe('4 of 5');
  });

  test('side cards fit inside the stage at 1280x720 and 900x720', async () => {
    const cases = [
      { viewportWidth: 1280, hostWidth: 1040, cardW: 20, cardH: 26, stageW: 64, stageH: 33 },
      { viewportWidth: 900, hostWidth: 660, cardW: 16, cardH: 23, stageW: 41.25, stageH: 28 },
    ];
    for (const spec of cases) {
      const host = clickableNode('main');
      host.clientWidth = spec.hostWidth;
      const fan = loadHomeInsightFan({ host, cards: fanCards(), viewportWidth: spec.viewportWidth });
      await fan._openHomeInsightFan('your_clock');
      const cards = host.querySelectorAll('.home-fan-card');
      expect(cards).toHaveLength(5);
      for (const card of cards) {
        const transform = card.style.transform || '';
        const x = Number(transform.match(/translateX\(([-0-9.]+)rem\)/)[1]);
        const y = Number(transform.match(/translateY\(([-0-9.]+)rem\)/)[1]);
        const rot = Math.abs(Number(transform.match(/rotate\(([-0-9.]+)deg\)/)[1]));
        const scale = Number(transform.match(/scale\(([-0-9.]+)\)/)[1]);
        const rad = rot * Math.PI / 180;
        const halfW = (spec.cardW * scale / 2) * Math.cos(rad) + (spec.cardH * scale / 2) * Math.sin(rad);
        const halfH = (spec.cardW * scale / 2) * Math.sin(rad) + (spec.cardH * scale / 2) * Math.cos(rad);
        expect(Math.abs(x) + halfW).toBeLessThanOrEqual(spec.stageW / 2 + 1e-6);
        expect(y + halfH).toBeLessThanOrEqual(spec.stageH / 2 + 1e-6);
      }
    }
  });

  test('old card builders, dots and their CSS are removed', () => {
    expect(viewsSource).toContain("api('/home/insights')");
    expect(viewsSource).not.toContain('_homeInsightCards');
    expect(viewsSource).not.toContain('_homeInsightFacts');
    expect(viewsSource).not.toContain('_paintHomeFanDots');
    expect(viewsSource).not.toContain('HOME_FAN_WEEKDAYS');
    expect(viewsSource).not.toContain('home-fan-dots');
    expect(viewsSource).not.toContain('home-fan-dot');
    expect(viewsSource).not.toContain('unsplash');

    const css = readFileSync(join(import.meta.dir, '../tidal_dl/gui/static/style.css'), 'utf8');
    expect(css).not.toContain('.home-fan-dots');
    expect(css).not.toContain('.home-fan-dot');
    expect(css).not.toContain('.home-fan-facts');
    expect(css).not.toContain('.home-fan-fact');
    expect(css).not.toContain('.home-fan-chevron');
    expect(css).not.toContain('.home-fan-back');
    expect(cssBlock(css, '.home-fan-card')).toMatch(/background:\s*var\(--bg-elevated\)/);
    // The token itself must stay opaque in BOTH appearances (HIG-MAT-01):
    // a translucent --bg-elevated would pass the rule above but re-introduce
    // glass. Scope each assertion to its scheme block and pin the full
    // declaration so a swapped or 8-digit-alpha value cannot pass.
    const rootBlock = css.match(/:root\s*\{[\s\S]*?\}/);
    expect(rootBlock).toBeTruthy();
    expect(rootBlock[0]).toMatch(/--bg-elevated:\s*#1a1814\s*;/);
    expect(rootBlock[0]).not.toMatch(/--bg-elevated:\s*#1a1814[0-9a-fA-F]{2}\s*;/);
    const lightBlock = css.match(/@media\s*\(prefers-color-scheme:\s*light\)\s*\{\s*:root\s*\{[\s\S]*?\}/);
    expect(lightBlock).toBeTruthy();
    expect(lightBlock[0]).toMatch(/--bg-elevated:\s*#ffffff\s*;/);
    expect(lightBlock[0]).not.toMatch(/--bg-elevated:\s*#ffffff[0-9a-fA-F]{2}\s*;/);
    expect(cssBlock(css, '.home-fan-card')).not.toContain('var(--glass)');
    expect(cssBlock(css, '.home-fan-stage')).toMatch(/flex-shrink:\s*0/);
    expect(cssBlock(css, '.home-fan-overlay')).toMatch(/overflow-y:\s*auto/);
    const navCss = cssBlock(css, '.home-fan-nav');
    expect(navCss).toMatch(/min-height:\s*48px/);
    expect(navCss).toMatch(/color:\s*var\(--accent\)/);
    expect(navCss).toMatch(/border:\s*1px solid var\(--accent\)/);
  });
});

function loadArtistTileWithClicks(navigate) {
  const helperSource = viewsSource.match(
    /function _artistTile\(artist, hero\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('artist tile helper not found');
  return new Function(
    'h',
    'textEl',
    'navigate',
    'a11yClick',
    'fetch',
    `${helperSource[0]}\nreturn _artistTile;`,
  )(
    clickableH,
    clickableTextEl,
    navigate,
    (el) => { el.setAttribute('tabindex', '0'); el.setAttribute('role', 'button'); },
    () => Promise.resolve({ json: async () => ({}) }),
  )({ name: 'Ironvale', play_count: 40, album_count: 2, track_count: 9 }, true);
}

function cssBlock(css, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = css.match(new RegExp(escaped + '\\s*\\{([^}]*)\\}'));
  if (!match) throw new Error('missing css block ' + selector);
  return match[1];
}

function clampingViewScroller(initial) {
  let scrollHeight = initial.scrollHeight;
  let scrollTop = initial.scrollTop || 0;
  const clientHeight = initial.clientHeight;
  return {
    id: 'view',
    clientHeight,
    _playlistRestoreAssign: false,
    get scrollHeight() { return scrollHeight; },
    set scrollHeight(value) { scrollHeight = value; },
    get scrollTop() { return scrollTop; },
    set scrollTop(value) {
      const max = Math.max(0, scrollHeight - clientHeight);
      const next = Number(value) || 0;
      scrollTop = Math.max(0, Math.min(max, next));
    },
  };
}

function loadPlaylistScrollRestore() {
  const start = viewsSource.indexOf('let _playlistScrollRestores =');
  const end = viewsSource.indexOf('function _playlistUnqueuedByPosition(');
  if (start < 0 || end < start) {
    throw new Error('playlist scroll restore helpers missing');
  }
  const extra = new Function(
    `${viewsSource.slice(start, end)}\nreturn { _armPlaylistScrollRestore, _tryPlaylistScrollRestore, _playlistUserScrollCancelsRestore };`,
  )();
  return Object.assign(loadPlaylistPageHelpers(), extra);
}

function loadPlaylistPageHelpers() {
  const start = viewsSource.indexOf('const PLAYLIST_PAGE_SIZE = 50;');
  const end = viewsSource.indexOf('async function loadPlaylistTracks(');
  const scrollStart = viewsSource.indexOf('function _appScrollEl(doc)');
  const scrollEnd = viewsSource.indexOf('// ---- /NAV STACK ----');
  if (start < 0 || end < start || scrollStart < 0 || scrollEnd < scrollStart) {
    throw new Error('playlist page helpers not found');
  }
  return new Function(
    `${viewsSource.slice(scrollStart, scrollEnd)}\n${viewsSource.slice(start, end)}\nreturn { PLAYLIST_PAGE_SIZE, playlistTracksUrl, _playlistVirtualRange, playlistViewKey, _playlistMoveIndex, _playlistEnsureVisibleScroll, _playlistListScrollTop, _playlistLaterPageFailure, _playlistKnownTrackCount, _playlistPlaceholderHeight, _playlistPageRetryPlan, _playlistShouldScanUpgrades, _armPlaylistScrollRestore, _tryPlaylistScrollRestore, _playlistUnqueuedByPosition, _appendPlaylistQueueEntries, _playlistFetchContinues, _playlistLeaveDecision, _playlistQueueIncomplete, _playlistListOffset, _playlistScrollParent, _appScrollEl };`,
  )();
}

describe('playlist first-page load', () => {
  test('playlist URL requests a page, not the whole list', () => {
    const helpers = loadPlaylistPageHelpers();
    expect(helpers.PLAYLIST_PAGE_SIZE).toBe(50);
    expect(helpers.playlistTracksUrl({ id: 'pl-1', last_updated: '2026-01-15T12:00:00+00:00', num_tracks: 500 }, 50, 0))
      .toBe('/playlists/pl-1/tracks?limit=50&offset=0&last_updated=2026-01-15T12%3A00%3A00%2B00%3A00&total=500');
  });

  test('virtual range only paints a window of a long playlist', () => {
    const helpers = loadPlaylistPageHelpers();
    const range = helpers._playlistVirtualRange(660, 400, 500, 66, 2);
    expect(range.start).toBe(8);
    expect(range.end).toBeLessThan(500);
    expect(range.height).toBe(500 * 66);
    expect(range.top).toBe(8 * 66);
  });

  test('keyboard selection moves within a list over 80 tracks and keeps the row visible', () => {
    const helpers = loadPlaylistPageHelpers();
    expect(helpers._playlistMoveIndex(0, 1, 120)).toBe(1);
    expect(helpers._playlistMoveIndex(0, -1, 120)).toBe(0);
    expect(helpers._playlistMoveIndex(119, 1, 120)).toBe(119);
    expect(helpers._playlistMoveIndex(null, 1, 120)).toBe(1);

    const row = 66;
    const view = 400;
    expect(helpers._playlistEnsureVisibleScroll(90, 0, view, row)).toBe((90 + 1) * row - view);
    expect(helpers._playlistEnsureVisibleScroll(2, 2000, view, row)).toBe(2 * row);
    expect(helpers._playlistEnsureVisibleScroll(10, 10 * row, view, row)).toBe(10 * row);
  });

  test('virtualized rows keep play-from-here, queue actions, and selection', () => {
    const paint = viewsSource.split('function _paintPlaylistVirtual')[1] || '';
    expect(paint).toContain('renderTrackRow(track, i + 1, tracks)');
    expect(viewsSource).toContain("startPlaybackFromList(track, allTracks)");
    expect(viewsSource).toContain("label: 'Play Next'");
    expect(viewsSource).toContain("label: 'Add to Queue'");
    expect(viewsSource).toMatch(/classList\.add\('selected'\)/);
    expect(viewsSource).toMatch(/ArrowDown|ArrowUp/);
    expect(viewsSource).toContain('_playlistMoveIndex');
    expect(viewsSource).toContain('_playlistEnsureVisibleScroll');
  });

  test('virtual paint uses list-relative scroll, not raw .main scrollTop', () => {
    const helpers = loadPlaylistPageHelpers();
    expect(helpers._playlistListScrollTop(1200, 400)).toBe(800);
    expect(helpers._playlistListScrollTop(200, 400)).toBe(0);
    const paint = viewsSource.split('function _paintPlaylistVirtual')[1].split('async function loadPlaylistTracks')[0];
    expect(paint).toContain('_playlistListScrollTop(');
    expect(paint).toContain('_playlistListOffset(');
    const css = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/style.css'),
      'utf8',
    );
    expect(css).toMatch(/\.tracks-virtual \.track[\s\S]*height:\s*66px/);
  });

  test('scroll paint, restore, and listeners use #view from the real layout', () => {
    const css = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/style.css'),
      'utf8',
    );
    const html = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/index.html'),
      'utf8',
    );
    const mainBody = cssBlock(css, '.main');
    const viewBody = cssBlock(css, '#view');
    expect(mainBody).toMatch(/overflow:\s*hidden/);
    expect(mainBody).not.toMatch(/overflow(?:-y)?:\s*(?:auto|scroll)/);
    expect(viewBody).toMatch(/overflow-y:\s*auto/);

    const mainAt = html.indexOf('<main class="main">');
    const viewAt = html.indexOf('<div id="view">');
    const mainEnd = html.indexOf('</main>', mainAt);
    expect(mainAt).toBeGreaterThan(0);
    expect(viewAt).toBeGreaterThan(mainAt);
    expect(viewAt).toBeLessThan(mainEnd);

    const main = {
      className: 'main',
      scrollTop: 44,
      clientHeight: 900,
      getBoundingClientRect() { return { top: 0 }; },
    };
    const view = {
      id: 'view',
      scrollTop: 20000,
      clientHeight: 800,
      parentElement: main,
      getBoundingClientRect() { return { top: 48 }; },
    };
    const trackList = {
      className: 'tracks',
      offsetTop: 420,
      parentElement: { className: 'album-detail-view', parentElement: view },
      getBoundingClientRect() { return { top: 48 + 420 - view.scrollTop }; },
    };
    const doc = {
      getElementById(id) { return id === 'view' ? view : null; },
      querySelector(sel) { return sel === '.main' ? main : null; },
    };

    const helpers = loadPlaylistPageHelpers();
    expect(helpers._appScrollEl(doc)).toBe(view);
    expect(helpers._appScrollEl(doc).scrollTop).toBe(20000);

    const previous = globalThis.document;
    globalThis.document = doc;
    let range;
    try {
      const scroller = helpers._playlistScrollParent(trackList);
      expect(scroller).toBe(view);
      const listOffset = helpers._playlistListOffset(trackList, scroller);
      const listScroll = helpers._playlistListScrollTop(scroller.scrollTop, listOffset);
      range = helpers._playlistVirtualRange(listScroll, scroller.clientHeight, 555, 66, 8);
      expect(listOffset).toBe(420);
      expect(listScroll).toBe(20000 - 420);
    } finally {
      if (previous === undefined) delete globalThis.document;
      else globalThis.document = previous;
    }
    expect(range.start).toBeGreaterThan(200);
    expect(range.end).toBeGreaterThan(range.start);
    expect(range.top).toBeLessThan(20000);
    expect(range.top + (range.end - range.start) * 66).toBeGreaterThan(20000 - 420);

    const navigateSrc = viewsSource.split('function navigate(view, opts)')[1].split("window.addEventListener('focus'")[0];
    expect(navigateSrc.match(/_appScrollEl\(document\)/g)).toHaveLength(2);
    expect(navigateSrc).toContain('scrollY: scrollEl ? scrollEl.scrollTop : 0');
    expect(navigateSrc).toContain('_tryPlaylistScrollRestore(');
    expect(navigateSrc).not.toContain('scrollEl.scrollTop = saved.scrollY');
    expect(viewsSource).toContain("navigate(null, { back: true })");
    expect(viewsSource).toContain('navigate(hash, hashOpts)');

    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('// ---- DOWNLOAD TRIGGER')[0];
    expect(load).toContain('_playlistScrollParent(trackList)');
    expect(load).toContain("addEventListener('scroll'");
    expect(load).toContain('_playlistListOffset(trackList, scrollParent)');
    expect(load).not.toContain('trackList.offsetTop');
    expect(load).not.toContain("querySelector('.main')");
  });

  test('playlist scroll restore applies the saved offset only once the scroller can hold it', () => {
    const helpers = loadPlaylistScrollRestore();
    const scroller = clampingViewScroller({ scrollHeight: 40000, clientHeight: 800 });
    const pending = helpers._armPlaylistScrollRestore(
      { 'playlist:pl-80': { scrollY: 5280 } },
      'playlist:pl-80',
      true,
    );
    const first = helpers._tryPlaylistScrollRestore(scroller, pending);
    const second = helpers._tryPlaylistScrollRestore(scroller, pending);
    expect(first).toEqual({ applied: true, scrollY: null, pending: false });
    expect(second).toEqual({ applied: true, scrollY: null, pending: false });
    expect(scroller.scrollTop).toBe(5280);
    const load = viewsSource.split('async function loadPlaylistTracks')[1] || '';
    expect(load).toContain('_tryPlaylistScrollRestore(');
    expect(load).not.toMatch(/restorePlaylistScroll\(\)/);
    expect(load).not.toContain('scrollParent.scrollTop = restore.scrollY');
  });

  test('playlist scroll restore waits until #view can hold the saved offset', () => {
    const css = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/style.css'),
      'utf8',
    );
    const html = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/index.html'),
      'utf8',
    );
    const mainBody = cssBlock(css, '.main');
    const viewBody = cssBlock(css, '#view');
    expect(mainBody).toMatch(/overflow:\s*hidden/);
    expect(viewBody).toMatch(/overflow-y:\s*auto/);
    const mainAt = html.indexOf('<main class="main">');
    const viewAt = html.indexOf('<div id="view">');
    const mainEnd = html.indexOf('</main>', mainAt);
    expect(viewAt).toBeGreaterThan(mainAt);
    expect(viewAt).toBeLessThan(mainEnd);

    const helpers = loadPlaylistScrollRestore();
    const saved = 19100;
    const view = clampingViewScroller({ scrollHeight: 863, clientHeight: 800, scrollTop: 0 });
    const doc = {
      getElementById(id) { return id === 'view' ? view : null; },
      querySelector(sel) { return sel === '.main' ? { className: 'main', scrollTop: 44 } : null; },
    };
    expect(helpers._appScrollEl(doc)).toBe(view);

    const pending = helpers._armPlaylistScrollRestore(
      { 'playlist:us': { scrollY: saved } },
      'playlist:us',
      true,
    );
    helpers._tryPlaylistScrollRestore(view, pending);
    expect(view.scrollTop).toBe(0);

    view.scrollHeight = (50 * 66) + 400;
    helpers._tryPlaylistScrollRestore(view, pending);
    expect(view.scrollTop).toBe(0);

    view.scrollHeight = 36935;
    helpers._tryPlaylistScrollRestore(view, pending);
    expect(Math.abs(view.scrollTop - saved)).toBeLessThanOrEqual(2);

    const paint = viewsSource.split('function _paintPlaylistVirtual')[1].split('async function loadPlaylistTracks')[0];
    const heightAt = paint.indexOf('spacer.style.height');
    const restoreAt = paint.indexOf('_tryPlaylistScrollRestore(');
    expect(heightAt).toBeGreaterThan(-1);
    expect(restoreAt).toBeGreaterThan(heightAt);

    const navigateSrc = viewsSource.split('function navigate(view, opts)')[1].split("window.addEventListener('focus'")[0];
    expect(navigateSrc).toContain('_tryPlaylistScrollRestore(');
    expect(navigateSrc).not.toContain('scrollEl.scrollTop = saved.scrollY');
    expect(navigateSrc).toContain('scrollEl.scrollTop = 0');
  });

  test('a user scroll during a pending playlist restore cancels it', () => {
    const helpers = loadPlaylistScrollRestore();
    const saved = 19100;
    const view = clampingViewScroller({ scrollHeight: 863, clientHeight: 800, scrollTop: 0 });
    const pending = helpers._armPlaylistScrollRestore(
      { 'playlist:us': { scrollY: saved } },
      'playlist:us',
      true,
    );
    helpers._tryPlaylistScrollRestore(view, pending);
    expect(pending.cancelled).toBe(false);

    helpers._playlistUserScrollCancelsRestore(pending, 'wheel');
    view.scrollHeight = 36935;
    view.scrollTop = 1200;
    helpers._tryPlaylistScrollRestore(view, pending);
    expect(view.scrollTop).toBe(1200);

    const clamp = helpers._armPlaylistScrollRestore(
      { 'playlist:us': { scrollY: saved } },
      'playlist:us',
      true,
    );
    helpers._playlistUserScrollCancelsRestore(clamp, 'scroll');
    expect(clamp.cancelled).toBe(false);
    view.scrollTop = 0;
    helpers._tryPlaylistScrollRestore(view, clamp);
    expect(Math.abs(view.scrollTop - saved)).toBeLessThanOrEqual(2);

    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('// ---- DOWNLOAD TRIGGER')[0];
    expect(load).toContain('_playlistUserScrollCancelsRestore');
    expect(load).toContain("'wheel'");
    expect(load).toContain("'touchmove'");
    expect(load).toContain("'touchstart'");
    expect(load).toContain("'mousedown'");
    expect(load).toContain("'pointerdown'");
    expect(load).toContain('PageDown');
    expect(load).toContain('ArrowUp');
    expect(load).not.toContain("cancelRestore('scroll')");
    expect(load).toContain("addEventListener('scroll'");
  });

  test('a known playlist length sizes the spacer before the first page', () => {
    const start = viewsSource.indexOf('function _playlistKnownTrackCount(');
    if (start < 0) throw new Error('_playlistKnownTrackCount missing');
    const helpers = loadPlaylistPageHelpers();
    expect(helpers._playlistKnownTrackCount({ num_tracks: 555 }, {}, 'playlist:us')).toBe(555);
    expect(helpers._playlistKnownTrackCount({ numberOfTracks: 440 }, {}, 'playlist:us')).toBe(440);
    expect(helpers._playlistKnownTrackCount(
      {},
      { 'playlist:us': { scrollY: 19100, playlistTracks: 555 } },
      'playlist:us',
    )).toBe(555);
    expect(helpers._playlistPlaceholderHeight(555)).toBe(555 * 66);

    const view = clampingViewScroller({ scrollHeight: 863, clientHeight: 800, scrollTop: 0 });
    const pending = helpers._armPlaylistScrollRestore(
      { 'playlist:us': { scrollY: 19100, playlistTracks: 555 } },
      'playlist:us',
      true,
    );
    view.scrollHeight = helpers._playlistPlaceholderHeight(555);
    helpers._tryPlaylistScrollRestore(view, pending);
    expect(Math.abs(view.scrollTop - 19100)).toBeLessThanOrEqual(2);

    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('await api(')[0];
    expect(load).toContain('_playlistKnownTrackCount(');
    expect(load).toContain('_paintPlaylistVirtual(');
    const navigateSrc = viewsSource.split('function navigate(view, opts)')[1].split("window.addEventListener('focus'")[0];
    expect(navigateSrc).toContain('playlistTracks');
  });

  test('later pages append by playlist position and keep duplicate tracks', () => {
    const helpers = loadPlaylistPageHelpers();
    const loaded = [];
    for (let i = 0; i < 555; i++) loaded.push({ id: i % 440, name: 'T' + (i % 440) });
    expect(new Set(loaded.map(track => track.id)).size).toBe(440);

    const queuedUntil = 50;
    const rest = helpers._playlistUnqueuedByPosition(loaded, queuedUntil);
    expect(rest).toHaveLength(505);
    expect(rest[0]).toBe(loaded[50]);

    const merged = helpers._appendPlaylistQueueEntries(
      loaded.slice(0, queuedUntil),
      loaded.slice(0, queuedUntil),
      0,
      rest,
      false,
    );
    expect(merged.queue).toHaveLength(555);
    expect(merged.queueOriginal.map(track => track.id)).toEqual(loaded.map(track => track.id));
    expect(viewsSource).not.toContain('_playlistUnqueuedTracks');
    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('// ---- DOWNLOAD TRIGGER')[0];
    expect(load).toContain('_syncPlaylistLiveQueue(loaded, queuedUntil, state.shuffle, stillThisFill())');
    expect(load).toContain('noteQueueStarted()');
  });

  test('shuffled page appends join the unplayed tail and stay in playlist order', () => {
    const helpers = loadPlaylistPageHelpers();
    const original = [
      { id: 'cur', _queueEntryId: 1 },
      { id: 'a', _queueEntryId: 2 },
      { id: 'b', _queueEntryId: 3 },
    ];
    const shuffled = [original[0], original[2], original[1]];
    const extra = [
      { id: 'dup', _queueEntryId: 4 },
      { id: 'dup', _queueEntryId: 5 },
    ];
    const merged = helpers._appendPlaylistQueueEntries(
      shuffled, original, 0, extra, true, () => 0,
    );
    expect(merged.queueOriginal.map(track => track._queueEntryId)).toEqual([1, 2, 3, 4, 5]);
    expect(merged.queue).toHaveLength(5);
    expect(merged.queue[0]).toBe(shuffled[0]);
    expect(merged.queue.map(track => track._queueEntryId)).toEqual([1, 5, 4, 3, 2]);
    expect(merged.queue.map(track => track._queueEntryId)).not.toEqual([1, 2, 3, 4, 5]);
  });

  test('leaving mid-load keeps a started queue and reports a replaced one', () => {
    const helpers = loadPlaylistPageHelpers();
    expect(helpers._playlistFetchContinues(false, true)).toBe(true);
    expect(helpers._playlistFetchContinues(false, false)).toBe(false);
    expect(helpers._playlistLeaveDecision(false, true, true, true)).toBe('continue');
    expect(helpers._playlistLeaveDecision(false, false, true, true)).toBe('stop');
    expect(helpers._playlistLeaveDecision(true, false, true, true)).toBe('continue');
    expect(helpers._playlistLeaveDecision(false, true, false, true)).toBe('handoff');
    expect(helpers._playlistLeaveDecision(false, true, false, false)).toBe('stop-incomplete');
    expect(helpers._playlistQueueIncomplete(true, 50, 555)).toBe(true);
    expect(helpers._playlistQueueIncomplete(true, 555, 555)).toBe(false);
    expect(helpers._playlistQueueIncomplete(false, 50, 555)).toBe(false);

    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('// ---- DOWNLOAD TRIGGER')[0];
    expect(load).toContain('_playlistLeaveDecision(');
    expect(load).toContain('Playlist queue incomplete (');
    expect(load).toContain('err.status === 429');
    expect(load).toContain("toast(message, 'error')");
    expect(load).toContain("rateLimited ? 'Tidal rate limit'");
  });

  test('a later playlist page 429 keeps rendered rows and will retry', () => {
    const start = viewsSource.indexOf('function _playlistLaterPageFailure(');
    if (start < 0) throw new Error('_playlistLaterPageFailure missing');
    const helpers = loadPlaylistPageHelpers();
    const later = helpers._playlistLaterPageFailure(50, 555, 429);
    expect(later.keepRows).toBe(true);
    expect(later.empty).toBe(false);
    expect(later.retry).toBe(true);
    expect(later.hasMore).toBe(true);
    expect(later.toast).toBe('Tidal rate limit — 50 of 555 loaded, will retry');

    const other = helpers._playlistLaterPageFailure(50, 555, 500);
    expect(other.keepRows).toBe(true);
    expect(other.empty).toBe(false);
    expect(other.retry).toBe(true);
    expect(other.toast).toContain('50 of 555');
    expect(other.toast).toContain('will retry');

    const first = helpers._playlistLaterPageFailure(0, 555, 429);
    expect(first.keepRows).toBe(false);
    expect(first.empty).toBe(true);
    expect(first.retry).toBe(false);

    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('// ---- DOWNLOAD TRIGGER')[0];
    expect(load).toContain('_playlistLaterPageFailure(');
    expect(load).toContain('failure.keepRows');
    expect(load).toContain('continuePages');
  });

  test('later playlist pages back off and still scan upgrades once the list finishes', () => {
    const start = viewsSource.indexOf('function _playlistPageRetryPlan(');
    if (start < 0) throw new Error('_playlistPageRetryPlan missing');
    const helpers = loadPlaylistPageHelpers();
    expect(helpers._playlistPageRetryPlan(1)).toEqual({
      delayMs: 1500, auto: true, toast: true, hasMore: true,
    });
    expect(helpers._playlistPageRetryPlan(2).toast).toBe(false);
    expect(helpers._playlistPageRetryPlan(2).delayMs).toBe(3000);
    expect(helpers._playlistPageRetryPlan(3).delayMs).toBe(6000);
    expect(helpers._playlistPageRetryPlan(4).delayMs).toBe(12000);
    expect(helpers._playlistPageRetryPlan(5).delayMs).toBe(24000);
    expect(helpers._playlistPageRetryPlan(5).delayMs).toBeLessThanOrEqual(30000);
    const stopped = helpers._playlistPageRetryPlan(6);
    expect(stopped.auto).toBe(false);
    expect(stopped.toast).toBe(false);
    expect(stopped.hasMore).toBe(true);
    expect(stopped.delayMs).toBe(null);

    expect(helpers._playlistShouldScanUpgrades(false, true, 555, 555)).toBe(true);
    expect(helpers._playlistShouldScanUpgrades(true, true, 555, 555)).toBe(false);
    expect(helpers._playlistShouldScanUpgrades(false, true, 50, 555)).toBe(false);
    expect(helpers._playlistShouldScanUpgrades(false, false, 555, 555)).toBe(false);

    const load = viewsSource.split('async function loadPlaylistTracks')[1].split('// ---- DOWNLOAD TRIGGER')[0];
    expect(load).toContain('_playlistPageRetryPlan(');
    expect(load).toContain('_playlistShouldScanUpgrades(');
    expect(load).not.toContain('!pageRetryTimer');
  });

  test('playlist detail is a drill-in view that restores scroll after navigating back', () => {
    const nav = loadNavStackHelpers();
    const helpers = loadPlaylistPageHelpers();
    expect(helpers.playlistViewKey({ id: 'pl-80' })).toBe('playlist:pl-80');
    expect(nav._isDrillInView('playlist:pl-80')).toBe(true);
    expect(nav._isTopLevelView('playlist:pl-80')).toBe(false);
    expect(nav._shouldShowNavBack('playlist:pl-80', 1)).toBe(true);

    const stack = [];
    nav._pushNav(stack, nav._snapshotOutgoing('playlist:pl-80', 'artist', '', 5280));
    const restored = nav._popNav(stack);
    expect(restored.view).toBe('playlist:pl-80');
    expect(restored.scrollY).toBe(5280);

    expect(viewsSource).toMatch(/navigate\(playlistViewKey\(/);
    expect(viewsSource).toContain("safeView.startsWith('playlist:')");
  });
});

describe('library album paging reconciliation', () => {
  function albumIds(from, to) {
    const ids = [];
    for (let i = from; i < to; i++) ids.push('release:' + i);
    return ids;
  }

  function albumPage(from, to, total, hasMore) {
    return {
      albums: albumIds(from, to).map(id => ({ id })),
      total,
      has_more: hasMore,
    };
  }

  function fragmentAware(node) {
    const append = node.appendChild.bind(node);
    node.appendChild = (child) => {
      if (child.tag === 'fragment') {
        child.children.forEach((entry) => append(entry));
        return child;
      }
      return append(child);
    };
    return node;
  }

  function loadLibraryAlbumPaging(api) {
    const start = viewsSource.indexOf('let librarySort = ');
    const end = viewsSource.indexOf('function _groupingDecisionPayload');
    const appendStart = viewsSource.indexOf('function _appendMissingAlbumCards');
    const appendEnd = viewsSource.indexOf('function renderRecentAlbumRow');
    if (start < 0 || end < start || appendStart < 0 || appendEnd < appendStart) {
      throw new Error('album paging block not found');
    }
    const document = {
      createDocumentFragment: () => createNode('fragment'),
    };
    const renderCard = (album) => {
      const card = createNode('div');
      card.dataset = { id: album.id };
      return card;
    };
    const block = viewsSource.slice(start, end) + viewsSource.slice(appendStart, appendEnd);
    return new Function(
      'api', 'document', '_renderAlbumCard', 'requestAnimationFrame',
      `${block}
       return {
         _getLibraryAlbumState,
         _loadNextLibraryAlbumPage,
         _appendMissingAlbumCards,
         currentRequestId: () => _libRequestId,
         nextRequestId: () => ++_libRequestId,
       };`,
    )(api, document, renderCard, (callback) => callback());
  }

  test('a page that lands while another view is showing leaves no gap behind', async () => {
    const requests = [];
    const api = (url) => new Promise((resolve) => requests.push({ url, resolve }));
    const paging = loadLibraryAlbumPaging(api);
    const query = 'aurora';
    const state = paging._getLibraryAlbumState(query);

    const viewA = paging.nextRequestId();
    const firstPage = paging._loadNextLibraryAlbumPage(query);
    expect(requests).toHaveLength(1);
    expect(requests[0].url).toContain('offset=0');
    requests.shift().resolve(albumPage(0, 80, 200, true));
    await firstPage;

    const grid = fragmentAware(createConnectedContainer());
    let rendered = paging._appendMissingAlbumCards(grid, state, 0, viewA, 80);
    expect(rendered).toBe(80);

    // Page two is requested, then the user navigates to another query and back.
    const secondPage = paging._loadNextLibraryAlbumPage(query);
    expect(requests[0].url).toContain('offset=80');
    paging.nextRequestId();
    requests.shift().resolve(albumPage(80, 160, 200, true));
    await secondPage;
    expect(state.albums).toHaveLength(160);

    const restored = paging.nextRequestId();
    const restoredGrid = fragmentAware(createConnectedContainer());
    rendered = paging._appendMissingAlbumCards(restoredGrid, state, 0, restored, 80);
    rendered = paging._appendMissingAlbumCards(restoredGrid, state, rendered, restored, 80);
    expect(rendered).toBe(160);
    expect(restoredGrid.children.map((card) => card.dataset.id)).toEqual(albumIds(0, 160));

    // The next request resumes after the cards on screen, not past them.
    const thirdPage = paging._loadNextLibraryAlbumPage(query);
    expect(requests).toHaveLength(1);
    expect(requests[0].url).toContain('offset=160');
    requests.shift().resolve(albumPage(160, 200, 200, false));
    await thirdPage;

    rendered = paging._appendMissingAlbumCards(restoredGrid, state, rendered, restored, 80);
    expect(rendered).toBe(200);
    expect(restoredGrid.children.map((card) => card.dataset.id)).toEqual(albumIds(0, 200));
  });

  test('concurrent load requests share one page instead of skipping an offset', async () => {
    const requests = [];
    const api = (url) => new Promise((resolve) => requests.push({ url, resolve }));
    const paging = loadLibraryAlbumPaging(api);
    const query = 'shared';

    const first = paging._loadNextLibraryAlbumPage(query);
    const joined = paging._loadNextLibraryAlbumPage(query);
    expect(requests).toHaveLength(1);
    requests[0].resolve(albumPage(0, 80, 200, true));
    await Promise.all([first, joined]);

    const state = paging._getLibraryAlbumState(query);
    expect(state.albums).toHaveLength(80);
    expect(state.nextOffset).toBe(80);
  });

  test('a page with no albums ends pagination instead of looping', async () => {
    const requests = [];
    const api = (url) => new Promise((resolve) => requests.push({ url, resolve }));
    const paging = loadLibraryAlbumPaging(api);
    const state = paging._getLibraryAlbumState('edge');

    const page = paging._loadNextLibraryAlbumPage('edge');
    requests[0].resolve({ albums: [], total: 40, has_more: true });
    await page;

    expect(state.hasMore).toBe(false);
  });
});

describe('Tidal album upgrade affordance and cap clarity', () => {
  function loadAlbumDetailHarness(apiImpl, stateOverrides = {}) {
    const start = viewsSource.indexOf('function _albumUpgradePlan(');
    const end = viewsSource.indexOf('// ---- DJAI VIEW ----');
    const block = start >= 0 && end > start ? viewsSource.slice(start, end) : '';
    if (!block.includes('async function renderAlbumDetail(')) {
      throw new Error('renderAlbumDetail block not found');
    }

    const qualityRank = (q, fmt, codec) => {
      const c = String(codec || '').toLowerCase();
      if (c === 'mp3' || c === 'aac') return 1;
      const u = String(q || '').toUpperCase();
      if (u === 'DOLBY_ATMOS') return 5;
      if (u === 'HI_RES_LOSSLESS') return 4;
      if (u === 'HI_RES' || u === 'MQA') return 3;
      if (u === 'LOSSLESS' || u === 'FLAC') return 2;
      if (u === 'HIGH') return 1;
      if (u === 'LOW') return 0;
      return 0;
    };
    const qualityLabel = (q, fmt, codec) => {
      const r = qualityRank(q, fmt, codec);
      if (r >= 3) return 'Hi-Res';
      if (r === 2) return 'Lossless';
      if (r >= 1) return 'Lossy';
      return 'Unknown';
    };

    const base = createH();
    const attachEvents = (node) => {
      node._listeners = {};
      node.addEventListener = (type, fn) => {
        node._listeners[type] = node._listeners[type] || [];
        node._listeners[type].push(fn);
      };
      if (typeof node.remove !== 'function') {
        node.remove = () => {
          if (node.parentNode && Array.isArray(node.parentNode.children)) {
            node.parentNode.children = node.parentNode.children.filter(c => c !== node);
          }
        };
      }
      node.click = async () => {
        for (const fn of (node._listeners.click || [])) {
          await fn({ stopPropagation() {}, preventDefault() {} });
        }
      };
      return node;
    };
    const h = (tag, props = {}, ...children) => attachEvents(base.h(tag, props, ...children));
    const textEl = (tag, value, className) => attachEvents(base.textEl(tag, value, className));
    const document = {
      createTextNode: (value) => h('#text', { textContent: String(value) }),
    };
    const ICONS = { arrowUp: 'arrow-up-svg' };
    const svgIcon = (markup) => h('span', { className: 'svg-icon', dataset: { icon: markup } });
    const renderTrackRow = (track) => h(
      'div',
      { className: 'track' },
      h('div', { className: 'track-meta' },
        textEl('div', track.name || '', 'track-name'),
        textEl('div', track.artist || '', 'track-artist'),
      ),
    );
    const toasts = [];
    const state = {
      view: 'album:777',
      queue: [],
      queueIndex: -1,
      playing: false,
      settings: { upgrade_target_quality: 'HI_RES_LOSSLESS' },
      ...stateOverrides,
    };

    // The sliced block references the shared download-icon const declared at
    // the top of views.js; pass its literal so the harness matches production.
    const dlIconSvg = viewsSource.match(/const DL_ICON_SVG = '([^']*)';/)[1];
    const fns = new Function(
      '_navBackControl', 'h', 'textEl', 'api', 'apiTidal', 'artGradient',
      'state', 'audio', 'playTrack', 'toast', 'qualityLabel', 'qualityRank',
      'refreshDlBadge', '_ensureGlobalSSE', 'renderTrackHeader', 'renderTrackRow',
      'svgIcon', 'ICONS', 'document', 'DL_ICON_SVG',
      `${block}\nreturn { _albumUpgradePlan, _setUpgradeBadge, renderAlbumDetail };`,
    )(
      () => null,
      h,
      textEl,
      apiImpl,
      apiImpl,
      () => 'gradient',
      state,
      { paused: true, pause() {}, play() {} },
      () => {},
      (message, type) => { toasts.push({ message, type }); },
      qualityLabel,
      qualityRank,
      () => {},
      () => {},
      () => h('div', { className: 'track-header' }),
      renderTrackRow,
      svgIcon,
      ICONS,
      document,
      dlIconSvg,
    );
    return { ...fns, toasts, h };
  }

  test('_albumUpgradePlan detects session cap and catalog upgradeability accurately', () => {
    const { _albumUpgradePlan } = loadAlbumDetailHarness(async () => ({}));
    const tracks = [
      { id: 1, name: 'T1', is_local: true, path: '/music/1.flac', quality: 'LOSSLESS', format: 'FLAC', codec: 'flac', catalog_quality: 'HI_RES_LOSSLESS', isrc: 'US1' },
      { id: 2, name: 'T2', is_local: false, quality: 'HI_RES_LOSSLESS', catalog_quality: 'HI_RES_LOSSLESS', isrc: 'US2' },
    ];

    const capped = _albumUpgradePlan(tracks, 'HI_RES_LOSSLESS', 'LOSSLESS');
    expect(capped.belowTarget).toHaveLength(1);
    expect(capped.catalogUpgradeable).toHaveLength(1);
    expect(capped.upgradableWithinSession).toHaveLength(0);
    expect(capped.sessionCapped).toBe(true);

    const uncapped = _albumUpgradePlan(tracks, 'HI_RES_LOSSLESS', 'HI_RES_LOSSLESS');
    expect(uncapped.belowTarget).toHaveLength(1);
    expect(uncapped.catalogUpgradeable).toHaveLength(1);
    expect(uncapped.sessionCapped).toBe(false);

    const lossyTrack = [
      { id: 3, name: 'T3', is_local: true, path: '/music/3.mp3', quality: 'HIGH', format: 'MP3', codec: 'mp3', catalog_quality: 'LOSSLESS', isrc: 'US3' },
    ];
    const partial = _albumUpgradePlan(lossyTrack, 'HI_RES_LOSSLESS', 'LOSSLESS');
    expect(partial.upgradableWithinSession).toHaveLength(1);
    expect(partial.sessionCapped).toBe(false);
  });

  test('renderAlbumDetail renders badges, cap note, and blocks doomed upgrade when session-capped', async () => {
    const calls = [];
    const api = async (url, opts) => {
      calls.push({ url, opts });
      if (url === '/albums/777/tracks') {
        return {
          album: { id: 777, name: 'Album X', artist: 'Artist A' },
          account_quality: 'LOSSLESS',
          tracks: [
            { id: 101, name: 'Track One', artist: 'Artist A', is_local: true, local_path: '/m/1.flac', quality: 'LOSSLESS', format: 'FLAC', codec: 'flac', catalog_quality: 'HI_RES_LOSSLESS', isrc: 'US101' },
          ],
        };
      }
      if (url === '/upgrade/probe') {
        return { results: [{ isrc: 'US101', tidal_track_id: 101, max_quality: 'HI_RES_LOSSLESS', upgradeable: true }] };
      }
      return { ok: true, count: 1 };
    };

    const { renderAlbumDetail, toasts, h } = loadAlbumDetailHarness(api);
    const container = h('div');
    await renderAlbumDetail(container, 777);

    const badge = container.querySelector('.upgrade-badge');
    expect(badge).not.toBeNull();
    expect(badge.querySelector('.svg-icon')).not.toBeNull();
    expect(badge.textContent).toContain('Hi-Res');
    expect(badge.textContent).not.toContain('\u2B06');

    const capNote = container.querySelector('.album-upgrade-cap-note');
    expect(capNote).not.toBeNull();
    expect(capNote.textContent).toContain('Lossless');

    const upgradeBtn = container.querySelector('.album-upgrade-btn');
    expect(upgradeBtn).not.toBeNull();
    expect(upgradeBtn.textContent).toBe('Check for Upgrades');

    await upgradeBtn.click();
    expect(calls.map(c => c.url)).toContain('/upgrade/probe');
    expect(upgradeBtn.textContent).toBe('Upgrade 1 Track');

    await upgradeBtn.click();
    expect(calls.map(c => c.url)).not.toContain('/upgrade/start');
    expect(toasts.some(t => t.type === 'warning' && t.message.includes('Lossless'))).toBe(true);
  });

  test('renderAlbumDetail starts /upgrade/start when session supports higher tier', async () => {
    const calls = [];
    const api = async (url, opts) => {
      calls.push({ url, opts });
      if (url === '/albums/888/tracks') {
        return {
          album: { id: 888, name: 'Album Y', artist: 'Artist B' },
          account_quality: 'HI_RES_LOSSLESS',
          tracks: [
            { id: 201, name: 'Track One', artist: 'Artist B', is_local: true, local_path: '/m/2.flac', quality: 'LOSSLESS', format: 'FLAC', codec: 'flac', catalog_quality: 'HI_RES_LOSSLESS', isrc: 'US201' },
          ],
        };
      }
      if (url === '/upgrade/probe') {
        return { results: [{ isrc: 'US201', tidal_track_id: 201, max_quality: 'HI_RES_LOSSLESS', upgradeable: true }] };
      }
      if (url === '/upgrade/start') {
        return { ok: true, count: 1 };
      }
      return {};
    };

    const { renderAlbumDetail, toasts, h } = loadAlbumDetailHarness(api);
    const container = h('div');
    await renderAlbumDetail(container, 888);

    expect(container.querySelector('.album-upgrade-cap-note')).toBeNull();
    const upgradeBtn = container.querySelector('.album-upgrade-btn');
    await upgradeBtn.click();
    expect(upgradeBtn.textContent).toBe('Upgrade 1 Track');

    await upgradeBtn.click();
    expect(calls.map(c => c.url)).toContain('/upgrade/start');
    expect(toasts.some(t => t.type === 'success' && t.message.includes('Upgrade started'))).toBe(true);
  });
});

describe('play source decisions', () => {
  const start = viewsSource.indexOf('function _playSourceForView(view) {');
  const end = viewsSource.indexOf('\nfunction _setQueueOrder', start);
  const playSourceForView = new Function(
    `${viewsSource.slice(start, end)}; return _playSourceForView;`,
  )();

  test('maps each view to its play source', () => {
    expect(playSourceForView('library')).toBe('library');
    expect(playSourceForView('album:123')).toBe('album');
    expect(playSourceForView('localalbum:Artist:Album')).toBe('album');
    expect(playSourceForView('localrelease:123')).toBe('album');
    expect(playSourceForView('artist:Someone')).toBe('artist');
    expect(playSourceForView('playlist:456')).toBe('playlist');
    expect(playSourceForView('search')).toBe('search');
    expect(playSourceForView('recent')).toBe('recent');
    expect(playSourceForView('recent-added')).toBe('recent');
    expect(playSourceForView('favorites')).toBe('favorites');
    expect(playSourceForView('home')).toBe('insight');
    expect(playSourceForView('downloads')).toBe('other');
    expect(playSourceForView('')).toBe('other');
  });

  test('lucky and insight plays pass their source explicitly', () => {
    expect(viewsSource).toContain("playTrack(track, 0, 'lucky')");
    expect(viewsSource).toContain("playTrack(track, 0, 'insight')");
  });
});
