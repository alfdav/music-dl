const { describe, expect, test } = require('bun:test');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');

const playerSource = readFileSync(
  join(import.meta.dir, '../tidal_dl/gui/static/player.js'),
  'utf8',
);

const apiSource = readFileSync(
  join(import.meta.dir, '../tidal_dl/gui/static/api.js'),
  'utf8',
);

function loadA11yClick() {
  const match = apiSource.match(/function a11yClick\(el\) \{[\s\S]*?\n\}/);
  if (!match) throw new Error('a11yClick helper not found');
  return new Function(`${match[0]}\nreturn a11yClick;`)();
}

function loadDecisionHelpers() {
  const helperSource = playerSource.match(
    /function _setupMustBlock\(setupData\) \{[\s\S]*?\n\}\n\nfunction _authStateNeedsExpiredBanner\(authState\) \{[\s\S]*?\n\}/,
  );

  if (!helperSource) throw new Error('Player decision helpers not found');

  return new Function(`${helperSource[0]}\nreturn { _setupMustBlock, _authStateNeedsExpiredBanner };`)();
}

function loadNowPlayingHelpers() {
  const helperSource = playerSource.match(
    /function _hasLocalPlayAffordance\(track\) \{[\s\S]*?\n\}\n\nfunction _nowPlayingDownloadHidden\(track, audioSrc\) \{[\s\S]*?\n\}\n\nfunction _nowPlayingSource\(track, audioSrc\) \{[\s\S]*?\n\}/,
  );

  if (!helperSource) throw new Error('now-playing helpers not found');

  return new Function(`${helperSource[0]}\nreturn { _nowPlayingDownloadHidden, _nowPlayingSource };`)();
}

function loadSearchRefreshHelper(state, document, doSearch) {
  const helperSource = playerSource.match(
    /async function _refreshSearchAfterLogin\(\) \{[\s\S]*?\n\}/,
  );

  if (!helperSource) throw new Error('Search refresh helper not found');

  return new Function(
    'state',
    'document',
    'doSearch',
    `${helperSource[0]}\nreturn _refreshSearchAfterLogin;`,
  )(state, document, doSearch);
}

function loadPlayableLocalPath() {
  const start = playerSource.indexOf('function _playableLocalPath(');
  if (start < 0) throw new Error('_playableLocalPath is missing');
  const end = playerSource.indexOf('\nfunction ', start + 1);
  return new Function(`${playerSource.slice(start, end)}\nreturn _playableLocalPath;`)();
}

function _playableLocalPathForTest(track) {
  return loadPlayableLocalPath()(track);
}

function _currentTrackLocalPathForTest(track) {
  return track?.local_path || track?.path || null;
}

function makeAudio() {
  return {
    src: '',
    muted: false,
    pause: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    load: () => {},
  };
}

function makeSessionStorage() {
  const storage = new Map();
  return {
    storage,
    api: {
      getItem: key => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
  };
}

function loadPlayTrack(audio, state, opts = {}) {
  const functionSource = playerSource.split('function playTrack(track, startAt, source) {')[1]
    .split('\nfunction updateNowPlaying(track) {')[0];


  const noop = () => {};
  return new Function(
    'audio',
    'state',
    '_currentTrackLocalPath',
    '_playableLocalPath',
    '_resetPlayCount',
    '_playCountTrack',
    '_cancelStorageWait',
    '_startStallWatch',
    '_recordRecentlyPlayed',
    'toast',
    'updatePlayButton',
    'updateNowPlaying',
    'handleLyricsTrackChange',
    '_updateMediaSession',
    '_fetchWaveform',
    'highlightPlayingTrack',
    'updatePlayerHeart',
    '_saveQueue',
    '_finishPlay',
    `let _lastPlaybackTime = 0;\nlet _pendingCanPlay = null;\nfunction playTrack(track, startAt, source) {${functionSource}\nreturn playTrack;`,
  )(audio, state, _currentTrackLocalPathForTest, _playableLocalPathForTest, opts.resetPlayCount || noop, opts.playCountTrack || null, opts.cancelStorageWait || noop, opts.startStallWatch || noop, noop, noop, opts.updatePlayButton || noop, noop, noop, noop, noop, noop, noop, noop, opts.finishPlay || noop);
}

function loadPreloadNext(state) {
  const functionSource = playerSource.split('function _preloadNext() {')[1]
    .split('\n// Trigger preload')[0];

  const preloadAudio = { src: '', load: () => {} };
  const preloadNext = new Function(
    'state',
    '_preloadAudio',
    '_currentTrackLocalPath',
    '_playableLocalPath',
    `let _preloadedSrc = '';\nfunction _preloadNext() {${functionSource}\nreturn _preloadNext;`,
  )(state, preloadAudio, _currentTrackLocalPathForTest, _playableLocalPathForTest);
  return { preloadAudio, preloadNext };
}

function loadRestorePosition(state, savedPosition) {
  const functionSource = playerSource.split('function _restorePosition() {')[1]
    .split('\n// Save on pause')[0];

  const audio = { src: '', addEventListener: () => {},
      removeEventListener: () => {}, };
  const restorePosition = new Function(
    'state', 'localStorage', '_trackKey', '_isResumePositionUsable',
    '_currentTrackLocalPath', '_playableLocalPath', 'audio', 'timeElapsed', 'formatTime',
    'timeTotal', 'progressFill', '_fetchWaveform',
    `function _restorePosition() {${functionSource}\nreturn _restorePosition;`,
  )(
    state,
    { getItem: () => JSON.stringify(savedPosition) },
    track => track.key,
    () => true,
    _currentTrackLocalPathForTest,
    _playableLocalPathForTest,
    audio,
    {},
    value => String(value),
    {},
    { style: {} },
    () => {},
  );
  return { audio, restorePosition };
}

function loadRepeatHandler(state) {
  const section = playerSource
    .split("btnRepeat.addEventListener('click', () => {")[1]
    .split('\nfunction _updateRepeatIcon')[0];
  const handlerBody = section.slice(0, section.lastIndexOf('});'));

  if (!handlerBody) throw new Error('repeat handler not found');

  const noop = () => {};
  const btnRepeat = {
    classList: { toggle: noop },
    querySelector: () => null,
    title: '',
  };
  return new Function(
    'state',
    'btnRepeat',
    '_updateRepeatIcon',
    '_saveQueue',
    '_savePlayerPrefs',
    `return () => {${handlerBody}};`,
  )(state, btnRepeat, noop, noop, noop);
}

function loadPlayButtonHandler(audio, state, playTrack, opts = {}) {
  const functionSource = playerSource.split('function _togglePlayback() {')[1]
    .split('\nbtnPlay.addEventListener')[0];


  return new Function(
    'audio',
    'state',
    'location',
    'playTrack',
    'updatePlayButton',
    '_lastPlaybackTime',
    '_storageWait',
    '_cancelStorageWait',
    `function _togglePlayback() {${functionSource}\nreturn _togglePlayback;`,
  )(
    audio,
    state,
    { href: 'http://localhost/' },
    playTrack,
    opts.updatePlayButton || (() => {}),
    opts.lastPlaybackTime || 0,
    opts.storageWait || null,
    opts.cancelStorageWait || (() => {}),
  );
}

function loadMediaSessionHandlers({ btnPlay, btnPrev, btnNext, audio, state }) {
  const block = playerSource.match(
    /if \('mediaSession' in navigator\) \{[\s\S]*?\n\}\n\n\/\/ ── Gapless Playback/,
  );
  if (!block) throw new Error('media session handlers not found');

  const handlers = {};
  const navigator = {
    mediaSession: {
      setActionHandler: (name, fn) => { handlers[name] = fn; },
    },
  };
  new Function(
    'navigator',
    'btnPlay',
    'btnPrev',
    'btnNext',
    'audio',
    'state',
    'handlers',
    '_cancelStorageWait',
    block[0],
  )(navigator, btnPlay, btnPrev, btnNext, audio, state, handlers, () => {});

  return handlers;
}

function loadFetchWaveform(fetchFn, generateWaveform) {
  const pathHelper = playerSource.match(
    /function _currentTrackLocalPath\(track\) \{[\s\S]*?\n\}/,
  );
  const fetchHelper = playerSource.match(
    /function _fetchWaveform\(track\) \{[\s\S]*?\n\}/,
  );
  if (!pathHelper || !fetchHelper) throw new Error('waveform fetch helpers not found');
  return new Function(
    'fetch',
    'generateWaveform',
    `${pathHelper[0]}\n${fetchHelper[0]}\nreturn _fetchWaveform;`,
  )(fetchFn, generateWaveform);
}

function loadWfLoop({ audio, bars, hires }) {
  const loopSource = playerSource.match(
    /function _wfLoop\(\) \{[\s\S]*?\n\}/,
  );
  if (!loopSource) throw new Error('_wfLoop not found');
  return new Function(
    'audio',
    '_wfBars',
    '_wfHires',
    'requestAnimationFrame',
    `let _wfAnimId = null;\n${loopSource[0]}\nreturn _wfLoop;`,
  )(audio, bars, hires, () => {});
}

function makeWfBar(baseScale) {
  return {
    _baseScale: baseScale,
    style: { transform: `scaleY(${baseScale.toFixed(3)})` },
    classList: {
      added: new Set(),
      add(name) { this.added.add(name); },
      remove(name) { this.added.delete(name); },
    },
  };
}

function loadUpgradeQualityJump(qualityTitle) {
  const helperSource = playerSource.match(
    /function _upgradeQualityJump\(result\) \{[\s\S]*?\n\}/,
  );

  if (!helperSource) throw new Error('upgrade quality label helper not found');

  return new Function(
    'qualityTitle',
    `${helperSource[0]}\nreturn _upgradeQualityJump;`,
  )(qualityTitle);
}

function loadWebUpdateCheck(updater, response, renderPanel, extras = {}) {
  const helperSource = playerSource.match(
    /function _checkWebUpdate\(\) \{[\s\S]*?\n\}/,
  );

  if (!helperSource) throw new Error('Web update check helper not found');

  const noop = () => {};
  return new Function(
    '_updater',
    'api',
    'document',
    '_isTauri',
    '_renderWebUpdaterPanel',
    '_renderWebUpdaterSettings',
    'h',
    'textEl',
    '_openExternal',
    'toastSticky',
    `${helperSource[0]}\nreturn _checkWebUpdate;`,
  )(
    updater,
    () => Promise.resolve(response),
    extras.document || { querySelector: () => null },
    () => false,
    renderPanel,
    noop,
    extras.h || noop,
    extras.textEl || noop,
    extras._openExternal || noop,
    extras.toastSticky || noop,
  );
}

function loadTidalStatusHelpers(sessionStorage) {
  const helperSource = playerSource.match(
    /const _REMOTE_PLAYBACK_UNAVAILABLE_KEY = 'remotePlaybackUnavailable';[\s\S]*?\n\}\n\n\/\/ Idle player title/,
  );

  if (!helperSource) throw new Error('Tidal status helpers not found');

  return new Function(
    'sessionStorage',
    helperSource[0].replace('\n\n// Idle player title', '\nreturn { _remotePlaybackUnavailable, _setRemotePlaybackUnavailable, _tidalStatusPresentation };'),
  )(sessionStorage);
}

function loadPlaybackStatusEvents(state, sessionStorage, refreshTidalStatus, extras = {}) {
  const sessionSource = playerSource.match(
    /const _REMOTE_PLAYBACK_UNAVAILABLE_KEY = 'remotePlaybackUnavailable';[\s\S]*?\n\}\n\nfunction _tidalStatusPresentation/,
  );
  const eventSource = playerSource.match(
    /let _consecutiveErrors = 0;[\s\S]*?\n\n\/\/ Seek/,
  );

  if (!sessionSource || !eventSource) throw new Error('Playback status events not found');
  const sessionHelpers = sessionSource[0].replace('\n\nfunction _tidalStatusPresentation', '');

  const audio = {
    handlers: {},
    addEventListener(name, handler) { this.handlers[name] = handler; },
  };
  const document = { querySelectorAll: () => [] };
  const playTrack = extras.playTrack || (() => { throw new Error('remote failure must not auto-skip'); });
  const api = extras.api || (async () => ({ done: true, reconciling: false }));
  const fetchFn = extras.fetch || (async () => ({ status: 403 }));
  const localPath = extras.localPath || _currentTrackLocalPathForTest;
  new Function(
    'audio',
    'state',
    'document',
    'sessionStorage',
    '_refreshTidalStatus',
    'toast',
    'toastSticky',
    'textEl',
    'updatePlayButton',
    'setWaveformPlaying',
    'playTrack',
    'setTimeout',
    'clearTimeout',
    'api',
    'fetch',
    '_currentTrackLocalPath',
    '_lastPlaybackTime',
    'Date',
    'triggerLogin',
    `${sessionHelpers}\n${eventSource[0]}\nreturn audio.handlers;`,
  )(
    audio, state, document, sessionStorage, refreshTidalStatus,
    extras.toast || (() => {}), extras.toastSticky || (() => ({ remove: () => {} })),
    extras.textEl || ((tag, text, className) => ({
      tag, text, className, remove: () => {},
      appendChild(child) { this.child = child; },
      addEventListener(name, fn) { this['on' + name] = fn; },
    })),
    () => {}, () => {}, playTrack, extras.setTimeout || (() => {}),
    extras.clearTimeout || (() => {}), api, fetchFn, localPath,
    extras.lastPlaybackTime || 0, extras.Date || Date,
    extras.triggerLogin || (() => {}),
  );

  return { events: audio.handlers, audio };
}

function loadTidalStatusRefresh(document, refreshStatusLights, loadAuthStatus) {
  const helperSource = playerSource.match(
    /function _refreshTidalStatus\(\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) return null;

  return new Function(
    'document',
    'refreshStatusLights',
    'loadAuthStatus',
    `${helperSource[0]}\nreturn _refreshTidalStatus;`,
  )(document, refreshStatusLights, loadAuthStatus);
}

function loadLoginSuccessHandler(deps = {}) {
  const helperSource = playerSource.match(
    /async function _handleLoginSuccess\(\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('Login success helper not found');

  return new Function(
    '_setRemotePlaybackUnavailable',
    '_clearNeedsAttentionToast',
    'refreshStatusLights',
    '_checkErrorBanners',
    '_refreshSearchAfterLogin',
    'document',
    'loadAuthStatus',
    'toast',
    `${helperSource[0]}\nreturn _handleLoginSuccess;`,
  )(
    deps.clearRemote || (() => {}),
    deps.clearNeedsAttentionToast || (() => {}),
    deps.refreshStatusLights || (() => {}),
    deps.checkBanners || (async () => {}),
    deps.refreshSearch || (async () => {}),
    deps.document || { getElementById: () => null },
    deps.loadAuthStatus || (async () => {}),
    deps.toast || (() => {}),
  );
}

function loadInitApp(deps) {
  const functionBody = playerSource
    .split('async function _initApp() {')[1]
    ?.split('\n// Setup check on load')[0];
  if (!functionBody) throw new Error('_initApp not found');

  return new Function(
    'api',
    'state',
    'refreshStatusLights',
    '_restorePlayerPrefs',
    '_restoreQueue',
    '_restorePosition',
    'initUpdater',
    '_checkWebUpdate',
    '_syncRecentFromServer',
    'navigate',
    'normalizeView',
    'location',
    `async function _initApp() {${functionBody}\nreturn _initApp;`,
  )(
    deps.api || (async () => ({})),
    deps.state || {},
    deps.refreshStatusLights || (() => {}),
    deps._restorePlayerPrefs || (() => {}),
    deps._restoreQueue || (() => {}),
    deps._restorePosition || (() => {}),
    deps.initUpdater || (() => {}),
    deps._checkWebUpdate || (() => {}),
    deps._syncRecentFromServer,
    deps.navigate,
    deps.normalizeView || ((view) => view || 'home'),
    deps.location || { hash: '' },
  );
}

function loadRecentSync(recentlyPlayed, api) {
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

function makePlayStore() {
  const data = {};
  return {
    getItem: key => (key in data ? data[key] : null),
    setItem: (key, value) => { data[key] = String(value); },
  };
}

function loadPlayLogging(opts = {}) {
  const start = playerSource.indexOf('let _playCountLogged = false;');
  const end = playerSource.indexOf('function _tickPlayCount()');
  if (start < 0 || end < 0) throw new Error('play logging helpers not found');

  const store = opts.localStorage || makePlayStore();
  let uuidSeq = 0;
  const cryptoStub = opts.crypto || { randomUUID: () => `uuid-${++uuidSeq}` };
  let secret = 'secret-1';
  const audioStub = opts.audio || { played: { length: 0 } };
  const stateStub = opts.state || { queueSource: 'other', shuffle: false };
  const log = new Function(
    'fetch',
    'localStorage',
    'crypto',
    'ensureUiSecret',
    'refreshCsrfToken',
    'Date',
    'audio',
    'state',
    'CSRF_TOKEN',
    '_cookieUiSecret',
    `${playerSource.slice(start, end)}
     return {
       _resetPlayCount, _logPlayEvent, _playPayload, _readPendingPlays, _flushPendingPlays,
       _finishPlay, _skipPayload,
       _setPlayFailed: value => { _playFailed = value; },
     };`,
  )(
    opts.fetch || (async () => ({ ok: true, status: 204 })),
    store,
    cryptoStub,
    async () => secret,
    async () => { secret = 'secret-2'; return secret; },
    { now: () => (opts.now || 1700000000) * 1000 },
    audioStub,
    stateStub,
    opts.csrfToken || '',
    opts.cookieUiSecret || (() => ''),
  );
  return { ...log, store, audio: audioStub, state: stateStub };
}

function loadEndedHandler(deps = {}) {
  const start = playerSource.indexOf("audio.addEventListener('ended', () => {");
  const end = playerSource.indexOf("\n\naudio.addEventListener('pause'", start);
  if (start < 0 || end < 0) throw new Error('ended handler not found');
  const block = playerSource.slice(start, end);
  const arrow = block.slice(block.indexOf('() => {'), block.lastIndexOf(');'));
  return new Function(
    'state',
    '_playCountTrack',
    '_logPlayEvent',
    '_finishPlay',
    'playTrack',
    'btnNext',
    'updatePlayButton',
    'progressFill',
    'timeElapsed',
    'localStorage',
    `return ${arrow};`,
  )(
    deps.state || { queue: [], queueIndex: 0, repeat: 'off', playing: true },
    deps.playCountTrack || null,
    deps.logPlayEvent || (() => {}),
    deps.finishPlay || (() => {}),
    deps.playTrack || (() => {}),
    deps.btnNext || { click: () => {} },
    deps.updatePlayButton || (() => {}),
    deps.progressFill || { style: {} },
    deps.timeElapsed || { textContent: '' },
    deps.localStorage || makePlayStore(),
  );
}

describe('player onboarding decisions', () => {
  test('blocks only when scan paths are missing', () => {
    const { _setupMustBlock } = loadDecisionHelpers();

    expect(_setupMustBlock({ logged_in: true, scan_paths_configured: false })).toBe(true);
    expect(_setupMustBlock({ logged_in: false, scan_paths_configured: true })).toBe(false);
  });

  test('shows expired banner only for an expired auth state', () => {
    const { _authStateNeedsExpiredBanner } = loadDecisionHelpers();

    expect(_authStateNeedsExpiredBanner('not_configured')).toBe(false);
    expect(_authStateNeedsExpiredBanner('expired')).toBe(true);
  });

  test('clears cached Tidal auth state and reruns the active search after login', async () => {
    const state = {
      view: 'search',
      searchQuery: 'coast',
      searchResults: { local: { tracks: [] }, tidal: null, tidalAuthRequired: true },
    };
    const resultsArea = { id: 'search-results' };
    const doSearch = async area => {
      expect(area).toBe(resultsArea);
      expect(state.searchResults).toBeNull();
      state.searchResults = { local: { tracks: [] }, tidal: { tracks: [{ id: '1' }] }, tidalAuthRequired: false };
    };
    const refreshSearch = loadSearchRefreshHelper(state, {
      querySelector: selector => selector === '.results' ? resultsArea : null,
    }, doSearch);

    await refreshSearch();

    expect(state.searchResults.tidalAuthRequired).toBe(false);
    expect(state.searchResults.tidal.tracks).toHaveLength(1);
  });

  test('clears a stale auth-required result without rerunning an inactive search', async () => {
    const state = {
      view: 'library',
      searchQuery: 'coast',
      searchResults: { local: { tracks: [] }, tidal: null, tidalAuthRequired: true },
    };
    const doSearch = async () => {
      throw new Error('inactive search should not rerun');
    };
    const refreshSearch = loadSearchRefreshHelper(state, {
      querySelector: () => ({ id: 'search-results' }),
    }, doSearch);

    await refreshSearch();

    expect(state.searchResults).toBeNull();
  });
});

describe('web update decisions', () => {
  test('keeps automatic no-update response so Settings shows current version', async () => {
    const settingsEl = { id: 'settings-updater' };
    const updater = { settingsEl, webUpdate: null };
    const response = {
      current_version: '1.6.9',
      latest_version: '1.6.8',
      update_available: false,
    };
    let renderedWith = null;
    const check = loadWebUpdateCheck(updater, response, container => {
      renderedWith = container;
    });

    await check();

    expect(updater.webUpdate).toBe(response);
    expect(renderedWith).toBe(settingsEl);
  });

  test('browser update message keeps the View button', async () => {
    const updater = { settingsEl: null, webUpdate: null };
    const response = {
      current_version: '1.6.9',
      latest_version: '1.7.0',
      update_available: true,
      release_url: 'https://example.test/releases/v1.7.0',
    };
    const shown = [];
    let openedUrl = null;
    const check = loadWebUpdateCheck(updater, response, () => {}, {
      h: makeFakeEl,
      textEl: makeFakeTextEl,
      toastSticky: el => { shown.push(el); return el; },
      _openExternal: url => { openedUrl = url; },
    });

    await check();

    expect(shown).toHaveLength(1);
    const labels = shown[0].children.filter(c => c.tag === 'button').map(b => b.textContent);
    expect(labels).toEqual(['View', '\u00d7']);
    shown[0].children.find(c => c.textContent === 'View').click();
    expect(openedUrl).toBe('https://example.test/releases/v1.7.0');
  });
});

function makeFakeEl(tag, attrs = {}) {
  return {
    tag,
    id: attrs.id || '',
    className: attrs.className || '',
    textContent: '',
    children: [],
    listeners: {},
    removed: false,
    attrs: {},
    style: {},
    parentNode: null,
    focused: false,
    get firstChild() { return this.children[0] || null; },
    appendChild(child) {
      this.children.push(child);
      if (child && typeof child === 'object') {
        child.parentNode = this;
        if (this._doc) {
          child._doc = this._doc;
          if (child.id) this._doc._elements.set(child.id, child);
        }
      }
      return child;
    },
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      return child;
    },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    setAttribute(k, v) { this.attrs[k] = v; },
    getAttribute(k) { return this.attrs[k]; },
    removeAttribute(k) { delete this.attrs[k]; },
    focus() {
      this.focused = true;
      if (this._doc) this._doc.activeElement = this;
    },
    remove() {
      this.removed = true;
      if (this.parentNode) {
        const i = this.parentNode.children.indexOf(this);
        if (i >= 0) this.parentNode.children.splice(i, 1);
        this.parentNode = null;
      }
      if (this._doc && this.id) this._doc._elements.delete(this.id);
    },
    click(ev) {
      if (this.listeners.click) {
        this.listeners.click(ev || { preventDefault() {}, stopPropagation() {} });
      }
    },
  };
}

function makeFakeTextEl(tag, text, className) {
  const el = makeFakeEl(tag, { className });
  el.textContent = text;
  return el;
}

function makeFakeDocument() {
  const elements = new Map();
  const doc = {
    _elements: elements,
    body: null,
    activeElement: null,
    settingsNav: null,
    createTextNode(text) { return { textContent: text }; },
    createElementNS(ns, tag) { return makeFakeEl(tag); },
    getElementById(id) { return elements.get(id) || null; },
    querySelector(sel) {
      return sel === '[data-view="settings"]' ? doc.settingsNav : null;
    },
  };
  const body = makeFakeEl('body');
  body._doc = doc;
  body.appendChild = function (child) {
    this.children.push(child);
    child.parentNode = this;
    child._doc = doc;
    if (child.id) elements.set(child.id, child);
    return child;
  };
  doc.body = body;
  return doc;
}

function makeFakeH(doc) {
  return function h(tag, attrs, ...children) {
    const el = makeFakeEl(tag, attrs || {});
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
        else if (k === 'className' || k === 'id') continue;
        else if (typeof v === 'boolean') { if (v) el.setAttribute(k, ''); }
        else el.setAttribute(k, v);
      }
    }
    for (const c of children) {
      if (typeof c === 'string') {
        const t = makeFakeEl('#text');
        t.textContent = c;
        el.appendChild(t);
      } else if (c) {
        el.appendChild(c);
      }
    }
    if (doc) el._doc = doc;
    return el;
  };
}

function walkFake(el, out = []) {
  if (!el || typeof el !== 'object') return out;
  out.push(el);
  for (const child of el.children || []) walkFake(child, out);
  return out;
}

function fakeByClass(root, cls) {
  return walkFake(root).filter(e => (e.className || '').split(/\s+/).includes(cls));
}

function fakeText(root) {
  return walkFake(root).map(e => e.textContent || '').join('\n');
}

function loadUpdaterCardHelpers(deps = {}) {
  const start = playerSource.indexOf('function _normalizeUpdaterState(us) {');
  const end = playerSource.indexOf('\nfunction _renderWebUpdaterPanel(', start);
  if (start < 0 || end < 0) throw new Error('Updater helpers not found');

  const updater = deps._updater || {
    state: null,
    settingsEl: null,
    webUpdate: null,
    laterVersion: null,
    hiddenDownloadVersion: null,
    samples: [],
  };
  const doc = deps.document || makeFakeDocument();
  const h = deps.h || makeFakeH(doc);
  const names = [
    '_updater', 'document', 'window', 'navigator', 'h', 'textEl', 'toast',
    '_hasTauriApi', '_tauriInvoke', '_savePosition', '_saveQueue', '_openExternal',
    '_currentAppVersionLabel', 'a11yClick', '_copyText',
  ];
  const values = [
    updater,
    doc,
    deps.window || {},
    deps.navigator || {},
    h,
    deps.textEl || makeFakeTextEl,
    deps.toast || (() => {}),
    deps._hasTauriApi || (() => true),
    deps._tauriInvoke || (() => Promise.resolve()),
    deps._savePosition || (() => {}),
    deps._saveQueue || (() => {}),
    deps._openExternal || (() => {}),
    deps._currentAppVersionLabel || (() => null),
    deps.a11yClick || loadA11yClick(),
    deps._copyText || (() => {}),
  ];
  const source = playerSource.slice(start, end);
  return new Function(
    ...names,
    `${source}
return {
  _normalizeUpdaterState, _formatBytes, _formatEta, _updaterEtaSeconds, _formatReleaseDate,
  _updaterDownloadLine, _updaterCardModel, _updaterReportFields, _updaterReportUrl,
  _updaterReportText, _updaterDownloadSamples, _shouldShowUpdaterCard, _updaterRetryAction,
  _relativeTime, _removeUpdaterCard, _closeUpdaterCard, openUpdaterCard,
  _updateUpdaterCardProgress, _updaterChecksList, _renderUpdaterCard,
  reportUpdaterProblem, copyUpdaterReport, _onUpdaterState, checkForUpdates, installUpdate,
  _renderUpdaterIndicator, renderUpdaterSettings,
};`,
  )(...values);
}

function loadInstallUpdate(updater, deps = {}) {
  const helperSource = playerSource.match(/function installUpdate\(\) \{[\s\S]*?\n\}/);
  if (!helperSource) throw new Error('installUpdate helper not found');

  return new Function(
    '_updater',
    '_hasTauriApi',
    '_savePosition',
    '_saveQueue',
    '_tauriInvoke',
    '_onUpdaterState',
    'toast',
    `${helperSource[0]}\nreturn installUpdate;`,
  )(
    updater,
    deps._hasTauriApi || (() => true),
    deps._savePosition || (() => {}),
    deps._saveQueue || (() => {}),
    deps._tauriInvoke || (() => Promise.resolve()),
    deps._onUpdaterState || (() => {}),
    deps.toast || (() => {}),
  );
}

describe('desktop update message', () => {
  const ready = {
    status: 'ready_to_install',
    current_version: '2.3.0',
    available_version: '2.4.0',
    notes: '- Fixed thing\n- Another',
    total_bytes: 52428800,
    error_message: '',
  };

  test('ready card shows what is new and one primary action', () => {
    const doc = makeFakeDocument();
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc) });

    helpers._renderUpdaterCard(ready);

    const card = doc.getElementById('updater-card');
    expect(card).not.toBeNull();
    expect(card.className).toContain('updater-card');
    expect(card.getAttribute('role')).toBe('dialog');
    expect(card.getAttribute('aria-labelledby')).toBe('updater-card-title');
    expect(card.getAttribute('data-state')).toBe('ready_to_install');
    expect(fakeByClass(card, 'updater-card-title')[0].textContent).toBe('Version 2.4.0 is ready');
    expect(fakeByClass(card, 'updater-card-version')[0].textContent).toBe('v2.3.0 → v2.4.0');
    expect(fakeByClass(card, 'updater-card-section-label')[0].textContent).toBe("What's new");
    const notes = fakeByClass(card, 'updater-card-notes')[0].children;
    expect(notes.map(n => n.textContent)).toEqual(['Fixed thing', 'Another']);
    expect(fakeByClass(card, 'updater-card-size')[0].textContent).toBe('50 MB · downloaded');
    const buttons = walkFake(card).filter(e => e.tag === 'button');
    expect(buttons.map(b => b.textContent)).toEqual(['Restart & Update', 'Later']);
    expect(buttons[0].focused).toBe(true);
  });

  test('card omits the notes section when notes are empty', () => {
    const doc = makeFakeDocument();
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc) });

    helpers._renderUpdaterCard({ ...ready, notes: '' });
    let card = doc.getElementById('updater-card');
    expect(fakeByClass(card, 'updater-card-section-label')).toHaveLength(0);
    expect(fakeByClass(card, 'updater-card-notes')).toHaveLength(0);

    helpers._renderUpdaterCard({ ...ready, notes: null });
    card = doc.getElementById('updater-card');
    expect(fakeByClass(card, 'updater-card-section-label')).toHaveLength(0);

    helpers._renderUpdaterCard({ ...ready, notes: null, current_version: '' });
    card = doc.getElementById('updater-card');
    expect(fakeByClass(card, 'updater-card-version')[0].textContent).toBe('v2.4.0');
  });

  test('error card shows checks and all-pass message', () => {
    const doc = makeFakeDocument();
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc) });
    const errorBase = {
      status: 'error',
      current_version: '2.3.0',
      available_version: '2.4.0',
      error_message: 'Install failed: permission denied',
    };

    helpers._renderUpdaterCard({
      ...errorBase,
      checks: [{ id: 'location', ok: true, message: 'App is in Applications' }],
    });
    let card = doc.getElementById('updater-card');
    expect(card.className).toContain('updater-card--error');
    expect(fakeText(card)).toContain('The usual causes are ruled out. Reporting this helps us find the real one.');
    expect(fakeByClass(card, 'updater-check--ok')).toHaveLength(1);
    expect(fakeByClass(card, 'updater-check-icon')[0].children[0].tag).toBe('svg');

    helpers._renderUpdaterCard({
      ...errorBase,
      checks: [{
        id: 'disk_space',
        ok: false,
        message: 'Not enough free space',
        hint: 'Free up space, then try again.',
      }],
    });
    card = doc.getElementById('updater-card');
    expect(fakeByClass(card, 'updater-check--bad')).toHaveLength(1);
    expect(fakeByClass(card, 'updater-check-icon')[0].children[0].tag).toBe('svg');
    expect(fakeText(card)).toContain('Not enough free space');
    expect(fakeByClass(card, 'updater-check-hint')[0].textContent).toBe('Free up space, then try again.');
    expect(fakeText(card)).not.toContain('The usual causes are ruled out');
    const buttons = walkFake(card).filter(e => e.tag === 'button');
    expect(buttons.map(b => b.textContent)).toEqual(['Try Again', 'Report a problem', 'Not now']);
    expect(fakeByClass(card, 'updater-card-foot-note')[0].textContent)
      .toBe('Report opens GitHub with these results filled in.');
  });

  test('Later hides the card for that version and new version reopens it', () => {
    const doc = makeFakeDocument();
    const updater = { laterVersion: null, hiddenDownloadVersion: null, samples: [] };
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc), _updater: updater });
    const trigger = makeFakeEl('button');
    trigger._doc = doc;
    doc.activeElement = trigger;

    helpers._renderUpdaterCard(ready);
    expect(doc.getElementById('updater-card')).not.toBeNull();
    walkFake(doc.getElementById('updater-card'))
      .find(e => e.tag === 'button' && e.textContent === 'Later').click();

    expect(updater.laterVersion).toBe('2.4.0');
    expect(doc.getElementById('updater-card')).toBeNull();
    expect(trigger.focused).toBe(true);
    expect(helpers._shouldShowUpdaterCard(ready, updater)).toBe(false);

    helpers._renderUpdaterCard(ready);
    expect(doc.getElementById('updater-card')).toBeNull();

    const next = { ...ready, available_version: '2.5.0' };
    expect(helpers._shouldShowUpdaterCard(next, updater)).toBe(true);
    helpers._renderUpdaterCard(next);
    expect(doc.getElementById('updater-card')).not.toBeNull();
  });

  test('downloading updates progress in place without replacing the card', () => {
    const doc = makeFakeDocument();
    const updater = { laterVersion: null, hiddenDownloadVersion: null, samples: [] };
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc), _updater: updater });
    const downloading = {
      status: 'downloading',
      current_version: '2.3.0',
      available_version: '2.4.0',
      progress_pct: 10,
      downloaded_bytes: 1048576,
      total_bytes: 52428800,
    };

    helpers._renderUpdaterCard(downloading);
    const card = doc.getElementById('updater-card');
    const bar = fakeByClass(card, 'updater-progress-bar')[0];
    const line = fakeByClass(card, 'updater-card-line')[0];
    const hide = walkFake(card).find(e => e.tag === 'button' && e.textContent === 'Hide');
    expect(bar.style.width).toBe('10%');
    expect(bar.getAttribute('aria-valuenow')).toBe('10');

    helpers._renderUpdaterCard({ ...downloading, progress_pct: 55, downloaded_bytes: 20 * 1048576 });

    expect(doc.getElementById('updater-card')).toBe(card);
    expect(walkFake(card).find(e => e.tag === 'button' && e.textContent === 'Hide')).toBe(hide);
    expect(bar.style.width).toBe('55%');
    expect(bar.getAttribute('aria-valuenow')).toBe('55');
    expect(line.textContent).toContain('20 MB of 50 MB');
    expect(line.textContent).toContain('55%');
  });

  test('unsupported install location shows a card with no report button', () => {
    const doc = makeFakeDocument();
    const updater = { laterVersion: null, hiddenDownloadVersion: null, unsupportedDismissed: false, samples: [] };
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc), _updater: updater });
    const state = {
      status: 'unsupported_install_context',
      current_version: '2.3.0',
      available_version: '2.4.0',
      checks: [{
        id: 'location',
        ok: false,
        message: 'The app is not in the Applications folder',
        hint: 'Move music-dl.app to Applications, then check again.',
      }],
    };

    expect(helpers._shouldShowUpdaterCard(state, updater)).toBe(true);
    helpers._onUpdaterState(state);
    let card = doc.getElementById('updater-card');
    expect(card).not.toBeNull();
    expect(card.getAttribute('data-state')).toBe('unsupported_install_context');
    expect(fakeByClass(card, 'updater-card-title')[0].textContent).toBe('Move the app to your Applications folder');
    expect(fakeByClass(card, 'updater-card-meta')[0].textContent).toBe('Updates can only be installed from Applications.');
    expect(fakeByClass(card, 'updater-check--bad')).toHaveLength(1);
    expect(fakeByClass(card, 'updater-check-icon')[0].children[0].tag).toBe('svg');
    expect(fakeByClass(card, 'updater-check-hint')[0].textContent).toBe('Move music-dl.app to Applications, then check again.');
    const buttons = walkFake(card).filter(e => e.tag === 'button');
    expect(buttons.map(b => b.textContent)).toEqual(['Not now']);
    expect(fakeText(card)).not.toContain('Report a problem');
    expect(fakeByClass(card, 'updater-card-copy')).toHaveLength(0);
    expect(card.className).not.toContain('updater-card--error');

    buttons[0].click();
    expect(doc.getElementById('updater-card')).toBeNull();
    expect(updater.unsupportedDismissed).toBe(true);
    expect(helpers._shouldShowUpdaterCard(state, updater)).toBe(false);

    helpers.openUpdaterCard();
    card = doc.getElementById('updater-card');
    expect(card).not.toBeNull();
    expect(updater.unsupportedDismissed).toBe(false);

    // Next non-unsupported state clears the dismissal flag.
    updater.unsupportedDismissed = true;
    helpers._onUpdaterState({ status: 'up_to_date', current_version: '2.3.0', available_version: '' });
    expect(updater.unsupportedDismissed).toBe(false);
    expect(doc.getElementById('updater-card')).toBeNull();
  });

  test('Hide hides downloading card but not the ready card', () => {
    const doc = makeFakeDocument();
    const updater = { laterVersion: null, hiddenDownloadVersion: null, samples: [] };
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc), _updater: updater });
    const downloading = {
      status: 'downloading',
      current_version: '2.3.0',
      available_version: '2.4.0',
      progress_pct: 42,
      downloaded_bytes: 1048576,
      total_bytes: 52428800,
    };

    helpers._renderUpdaterCard(downloading);
    let card = doc.getElementById('updater-card');
    const bar = fakeByClass(card, 'updater-progress-bar')[0];
    expect(bar.style.width).toBe('42%');
    expect(bar.getAttribute('role')).toBe('progressbar');
    expect(bar.getAttribute('aria-valuenow')).toBe('42');
    expect(bar.getAttribute('aria-valuemin')).toBe('0');
    expect(bar.getAttribute('aria-valuemax')).toBe('100');
    expect(fakeByClass(card, 'updater-card-line')[0].getAttribute('aria-live')).toBe('polite');
    expect(walkFake(card).filter(e => e.tag === 'button').map(b => b.textContent)).toEqual(['Hide']);

    walkFake(card).find(e => e.tag === 'button' && e.textContent === 'Hide').click();
    expect(updater.hiddenDownloadVersion).toBe('2.4.0');
    expect(doc.getElementById('updater-card')).toBeNull();
    expect(helpers._shouldShowUpdaterCard(downloading, updater)).toBe(false);

    const readyState = { status: 'ready_to_install', available_version: '2.4.0', current_version: '2.3.0' };
    expect(helpers._shouldShowUpdaterCard(readyState, updater)).toBe(true);

    updater.hiddenDownloadVersion = null;
    helpers._renderUpdaterCard({ ...downloading, total_bytes: null });
    card = doc.getElementById('updater-card');
    expect(fakeByClass(card, 'updater-progress-bar')[0].getAttribute('aria-valuenow')).toBeUndefined();
  });

  test('retry action installs after install failure and re-checks after download failure', () => {
    const doc = makeFakeDocument();
    const invoked = [];
    const updater = { laterVersion: null, hiddenDownloadVersion: null, samples: [] };
    const helpers = loadUpdaterCardHelpers({
      document: doc,
      h: makeFakeH(doc),
      _updater: updater,
      _tauriInvoke: cmd => { invoked.push(cmd); return Promise.resolve(); },
    });

    expect(helpers._updaterRetryAction({ error_message: 'Install failed: permission denied' })).toBe('install');
    expect(helpers._updaterRetryAction({ error_message: 'Download failed: timeout' })).toBe('check');
    expect(helpers._updaterRetryAction({})).toBe('check');

    helpers._renderUpdaterCard({
      status: 'error',
      current_version: '2.3.0',
      available_version: '2.4.0',
      error_message: 'Install failed: permission denied',
      checks: [],
    });
    walkFake(doc.getElementById('updater-card'))
      .find(e => e.tag === 'button' && e.textContent === 'Try Again').click();
    expect(invoked).toEqual(['install_update']);

    helpers._renderUpdaterCard({
      status: 'error',
      current_version: '2.3.0',
      available_version: '2.4.0',
      error_message: 'Download failed: timeout',
      checks: [],
    });
    walkFake(doc.getElementById('updater-card'))
      .find(e => e.tag === 'button' && e.textContent === 'Try Again').click();
    expect(invoked).toEqual(['install_update', 'check_for_updates']);
  });

  test('report button opens the prefilled GitHub url', async () => {
    const errorState = {
      status: 'error',
      current_version: '2.3.0',
      available_version: '2.4.0',
      error_message: 'Install failed: boom',
      checks: [{ id: 'location', ok: true, message: 'App is in Applications' }],
    };
    const opened = [];
    const helpers = loadUpdaterCardHelpers({
      _updater: { state: errorState, laterVersion: null, hiddenDownloadVersion: null, samples: [] },
      _tauriInvoke: () => Promise.resolve({ platform: 'macos', error: 'boom', logs: 'log line' }),
      _openExternal: url => opened.push(url),
    });

    await helpers.reportUpdaterProblem();

    expect(opened).toHaveLength(1);
    expect(opened[0]).toContain('https://github.com/alfdav/music-dl/issues/new');
    expect(opened[0]).toContain('template=bug-report.yml');
    expect(opened[0]).toContain('platform=macos');

    const fallback = [];
    const failing = loadUpdaterCardHelpers({
      _updater: { state: errorState, laterVersion: null, hiddenDownloadVersion: null, samples: [] },
      _tauriInvoke: () => Promise.reject(new Error('no ipc')),
      _openExternal: url => fallback.push(url),
    });

    await failing.reportUpdaterProblem();

    expect(fallback).toHaveLength(1);
    expect(fallback[0]).toContain('template=bug-report.yml');
    expect(fallback[0]).toContain('platform=unknown');

    // A throw from _openExternal must not trigger a second open with fallback details.
    let throws = 0;
    const throwing = loadUpdaterCardHelpers({
      _updater: { state: errorState, laterVersion: null, hiddenDownloadVersion: null, samples: [] },
      _tauriInvoke: () => Promise.resolve({ platform: 'macos', error: 'boom', logs: 'log line' }),
      _openExternal: () => { throws += 1; throw new Error('open failed'); },
    });
    await throwing.reportUpdaterProblem().catch(() => {});
    expect(throws).toBe(1);
  });

  test('copy details uses the shared clipboard helper and toasts on failure', async () => {
    const copied = [];
    const toasts = [];
    const errorState = {
      status: 'error',
      current_version: '2.3.0',
      available_version: '2.4.0',
      error_message: 'Install failed: boom',
      checks: [{ id: 'disk_space', ok: false, message: 'Not enough free space' }],
    };
    const doc = makeFakeDocument();
    const helpers = loadUpdaterCardHelpers({
      document: doc,
      h: makeFakeH(doc),
      _updater: { state: errorState, laterVersion: null, hiddenDownloadVersion: null, samples: [] },
      _tauriInvoke: () => Promise.resolve({ platform: 'macos', error: 'boom', logs: 'log line' }),
      _copyText: (text, msg) => { copied.push([text, msg]); },
      toast: (msg, type) => toasts.push([msg, type]),
    });
    helpers._renderUpdaterCard(errorState);
    const copyLink = fakeByClass(doc.getElementById('updater-card'), 'updater-card-copy')[0];
    expect(copyLink.textContent).toBe('Copy details');
    copyLink.click();
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(copied).toHaveLength(1);
    expect(copied[0][0]).toContain('Checks:');
    expect(copied[0][1]).toBe('Details copied');
    expect(toasts).toEqual([]);

    const failedToasts = [];
    const failing = loadUpdaterCardHelpers({
      _updater: { state: errorState, laterVersion: null, hiddenDownloadVersion: null, samples: [] },
      _tauriInvoke: () => Promise.reject(new Error('no ipc')),
      toast: (msg, type) => failedToasts.push([msg, type]),
    });
    await failing.copyUpdaterReport();
    expect(failedToasts).toEqual([['Could not copy details', 'error']]);
  });

  test('empty-version error card has no pill, plain report title and Not now sticks', () => {
    const doc = makeFakeDocument();
    const updater = { laterVersion: null, hiddenDownloadVersion: null, samples: [] };
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc), _updater: updater });
    const state = {
      status: 'error',
      current_version: '2.3.0',
      available_version: '',
      error_message: 'Check failed: network timeout',
      checks: [{ id: 'error_clue', ok: false, message: "Couldn't reach the update server" }],
    };

    helpers._renderUpdaterCard(state);
    let card = doc.getElementById('updater-card');
    expect(card).not.toBeNull();
    expect(fakeByClass(card, 'updater-card-version')).toHaveLength(0);
    expect(fakeText(card)).not.toContain('→ v');

    const fields = helpers._updaterReportFields(state, { platform: 'macOS (arm64)' });
    expect(fields.title).toBe('Update failed on macOS (arm64)');
    expect(fields.title).not.toContain('Update to');

    walkFake(card).find(e => e.tag === 'button' && e.textContent === 'Not now').click();
    expect(updater.laterVersion).toBe('error|Check failed: network timeout');
    expect(helpers._shouldShowUpdaterCard(state, updater)).toBe(false);
    helpers._renderUpdaterCard(state);
    expect(doc.getElementById('updater-card')).toBeNull();

    const otherError = { ...state, error_message: 'Check failed: dns error' };
    expect(helpers._shouldShowUpdaterCard(otherError, updater)).toBe(true);
    helpers._renderUpdaterCard(otherError);
    card = doc.getElementById('updater-card');
    expect(card).not.toBeNull();
  });

  test('nav dot shows for downloading, ready and error and opens the card on click', () => {
    const doc = makeFakeDocument();
    const updater = { state: null, laterVersion: null, hiddenDownloadVersion: null, samples: [] };
    const helpers = loadUpdaterCardHelpers({ document: doc, h: makeFakeH(doc), _updater: updater });
    const nav = makeFakeEl('div');
    nav.querySelector = sel => nav.children.find(
      c => (c.className || '').split(/\s+/).includes(sel.replace('.', '')),
    ) || null;
    doc.settingsNav = nav;

    for (const status of ['downloading', 'ready_to_install', 'error']) {
      helpers._renderUpdaterIndicator({ status, available_version: '2.4.0' });
      const dot = nav.querySelector('.updater-nav-badge');
      expect(dot).not.toBeNull();
      expect(dot.textContent).toBe('1');
    }

    helpers._renderUpdaterIndicator({ status: 'up_to_date' });
    expect(nav.querySelector('.updater-nav-badge')).toBeNull();

    updater.state = {
      status: 'ready_to_install',
      current_version: '2.3.0',
      available_version: '2.4.0',
    };
    helpers._renderUpdaterIndicator(updater.state);
    nav.querySelector('.updater-nav-badge').click();
    expect(doc.getElementById('updater-card')).not.toBeNull();

    // Keyboard: Enter on the dot opens the card too.
    helpers._closeUpdaterCard('later', '2.4.0');
    expect(doc.getElementById('updater-card')).toBeNull();
    const dot = nav.querySelector('.updater-nav-badge');
    expect(dot.getAttribute('role')).toBe('button');
    dot.listeners.keydown({ key: 'Enter', preventDefault() {} });
    expect(doc.getElementById('updater-card')).not.toBeNull();
  });

  test('relative time formats minutes and hours', () => {
    const helpers = loadUpdaterCardHelpers();

    expect(helpers._relativeTime(1000, 1030)).toBe('just now');
    expect(helpers._relativeTime(1000, 1000 + 5 * 60)).toBe('5 minutes ago');
    expect(helpers._relativeTime(1000, 1000 + 2 * 3600)).toBe('2 hours ago');
    expect(helpers._relativeTime(1000, 1000 + 3 * 86400)).toBe('3 days ago');
    expect(helpers._relativeTime(1000, 1000 + 60)).toBe('1 minute ago');
    expect(helpers._relativeTime(1000, 1000 + 3600)).toBe('1 hour ago');
    expect(helpers._relativeTime(1000, 1000 + 86400)).toBe('1 day ago');
  });

  test('settings panel shows status, last checked and Check Now', () => {
    const doc = makeFakeDocument();
    const container = makeFakeEl('div');
    container._doc = doc;
    const helpers = loadUpdaterCardHelpers({
      document: doc,
      h: makeFakeH(doc),
      _updater: { state: null, settingsEl: null, laterVersion: null, hiddenDownloadVersion: null, samples: [] },
    });
    const now = Math.floor(Date.now() / 1000);

    helpers.renderUpdaterSettings(container, {
      status: 'ready_to_install',
      current_version: '2.3.0',
      available_version: '2.4.0',
      last_checked_at: now - 600,
    });
    let text = fakeText(container);
    expect(text).toContain('About / Updates');
    expect(text).toContain('Current version: 2.3.0');
    expect(text).toContain('Version 2.4.0 is ready');
    expect(text).toContain('10 minutes ago');
    let buttons = walkFake(container).filter(e => e.tag === 'button');
    expect(buttons.map(b => b.textContent)).toEqual(['Check Now', 'Restart & Update']);
    expect(buttons[0].getAttribute('disabled')).toBeUndefined();

    helpers.renderUpdaterSettings(container, {
      status: 'downloading',
      current_version: '2.3.0',
      available_version: '2.4.0',
      progress_pct: 30,
      last_checked_at: now - 30,
    });
    text = fakeText(container);
    expect(text).toContain('Downloading… 30%');
    expect(text).toContain('just now');
    buttons = walkFake(container).filter(e => e.tag === 'button');
    expect(buttons.map(b => b.textContent)).toEqual(['Check Now']);
    expect(buttons[0].getAttribute('disabled')).toBe('');

    helpers.renderUpdaterSettings(container, {
      status: 'error',
      current_version: '2.3.0',
      available_version: '2.4.0',
      error_message: 'Install failed: x',
      last_checked_at: null,
    });
    expect(fakeText(container)).toContain('Update paused');
  });

  test('install saves queue and position before invoking install', () => {
    const updater = { laterVersion: '2.4.0', hiddenDownloadVersion: null };
    const calls = [];
    const install = loadInstallUpdate(updater, {
      _savePosition: () => calls.push('savePosition'),
      _saveQueue: () => calls.push('saveQueue'),
      _tauriInvoke: cmd => { calls.push(cmd); return Promise.resolve(); },
    });

    install();

    expect(calls).toEqual(['savePosition', 'saveQueue', 'install_update']);
    expect(updater.laterVersion).toBe(null);
  });

  test('failed install state event replaces the catch toast', async () => {
    const updater = { laterVersion: null, hiddenDownloadVersion: null };
    const toasts = [];
    const makeInstall = rejection => loadInstallUpdate(updater, {
      _tauriInvoke: () => Promise.reject(rejection),
      toast: (msg, type) => toasts.push([msg, type]),
    });

    makeInstall('Install failed: permission denied')();
    makeInstall('No staged update available')();
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(toasts).toEqual([["Couldn't install the update. Try again.", 'error']]);
  });

  test('only the install buttons call installUpdate', () => {
    const calls = playerSource.match(/(?<!function )installUpdate\(\)/g) || [];
    expect(calls).toHaveLength(3);
  });
});

describe('now-playing download visibility', () => {
  test('hides Download for a local library track', () => {
    const { _nowPlayingDownloadHidden: hidden } = loadNowPlayingHelpers();

    expect(hidden({ is_local: true, name: 'Paperlane' }, '')).toBe(true);
  });

  test('shows Download for a Tidal-only queue item', () => {
    const { _nowPlayingDownloadHidden: hidden } = loadNowPlayingHelpers();

    expect(hidden({ id: 42, name: 'Paperlane', artist: 'Marlo, VINCE', is_local: false }, '/api/playback/stream/42')).toBe(false);
  });

  test('hides Download when a Tidal item is already stamped local', () => {
    const { _nowPlayingDownloadHidden: hidden } = loadNowPlayingHelpers();

    expect(hidden({
      id: 42,
      is_local: true,
      local_path: '/music/Marlo, VINCE/Once More/Paperlane.flac',
    }, '/api/playback/stream/42')).toBe(true);
    expect(hidden({
      id: 42,
      is_local: false,
      local_path: '/music/Marlo, VINCE/Once More/Paperlane.flac',
    }, '/api/playback/stream/42')).toBe(true);
    expect(hidden({
      id: 42,
      is_local: false,
      path: '/music/Marlo, VINCE/Once More/Paperlane.flac',
    }, '/api/playback/stream/42')).toBe(false);
  });

  test('hides Download when audio is already a local playback URL', () => {
    const { _nowPlayingDownloadHidden: hidden } = loadNowPlayingHelpers();

    expect(hidden(
      { id: 42, is_local: false },
      '/api/playback/local?path=%2Fmusic%2FPaperlane.flac',
    )).toBe(true);
  });
});

describe('now-playing source chip', () => {
  test('matches the audio src over queue flags', () => {
    const { _nowPlayingSource: source } = loadNowPlayingHelpers();

    expect(source(
      { id: 42, is_local: false },
      '/api/playback/local?path=%2Fmusic%2FPaperlane.flac',
    )).toBe('local');
    expect(source(
      { id: 42, is_local: true, local_path: '/music/Paperlane.flac' },
      '/api/playback/stream/42',
    )).toBe('tidal');
  });

  test('falls back to on-disk vs Tidal id when src is empty', () => {
    const { _nowPlayingSource: source } = loadNowPlayingHelpers();

    expect(source({ is_local: true, name: 'Paperlane' }, '')).toBe('local');
    expect(source({ path: '/music/Paperlane.flac' }, '')).toBe(null);
    expect(source({ local_path: '/music/Paperlane.flac' }, '')).toBe('local');
    expect(source({ id: 42, name: 'Paperlane' }, '')).toBe('tidal');
  });

  test('hides when idle and pairs source with the download hide rule', () => {
    const { _nowPlayingSource: source } = loadNowPlayingHelpers();
    const { _nowPlayingDownloadHidden: hidden } = loadNowPlayingHelpers();

    expect(source(null, '')).toBe(null);

    const localSrc = '/api/playback/local?path=%2Fmusic%2FPaperlane.flac';
    const localTrack = {
      id: 42,
      is_local: true,
      local_path: '/music/Marlo, VINCE/Once More/Paperlane.flac',
    };
    expect(source(localTrack, localSrc)).toBe('local');
    expect(hidden(localTrack, localSrc)).toBe(true);

    const streamTrack = { id: 99, name: 'Paperlane', is_local: false };
    const streamSrc = '/api/playback/stream/99';
    expect(source(streamTrack, streamSrc)).toBe('tidal');
    expect(hidden(streamTrack, streamSrc)).toBe(false);
  });

  test('paints a text source-tag in the now-sub-row', () => {
    const html = readFileSync(
      join(import.meta.dir, '../tidal_dl/gui/static/index.html'),
      'utf8',
    );

    expect(html).toContain('id="now-source"');
    expect(html).toMatch(/now-sub-row[\s\S]*id="now-source"/);
    expect(playerSource).toContain("el.className = 'source-tag ' + (source === 'local' ? 'local-tag' : 'tidal-tag')");
    expect(playerSource).toContain('el.textContent = source');
  });
});

describe('local playback decisions', () => {
  test('uses either local path key and streams only remote tracks', () => {
    const localPathAudio = makeAudio();
    const pathAudio = makeAudio();
    const remoteAudio = makeAudio();
    const invalidLocalAudio = makeAudio();

    loadPlayTrack(localPathAudio, { playing: false })({
      id: 1,
      is_local: true,
      local_path: '/music/local path.flac',
    });
    loadPlayTrack(pathAudio, { playing: false })({
      id: 2,
      is_local: true,
      path: '/music/favorite.flac',
    });
    loadPlayTrack(remoteAudio, { playing: false })({ id: 3, is_local: false });
    loadPlayTrack(invalidLocalAudio, { playing: false })({ is_local: true });

    expect(localPathAudio.src).toBe('/api/playback/local?path=%2Fmusic%2Flocal%20path.flac');
    expect(pathAudio.src).toBe('/api/playback/local?path=%2Fmusic%2Ffavorite.flac');
    expect(remoteAudio.src).toBe('/api/playback/stream/3');
    expect(invalidLocalAudio.src).toBe('');
  });

  test('does not play a dead library path as local or Tidal', () => {
    const deadLocal = makeAudio();
    const deadWithTidalId = makeAudio();

    loadPlayTrack(deadLocal, { playing: false })({
      is_local: false,
      playable: false,
      path: '/music/dead.flac',
    });
    loadPlayTrack(deadWithTidalId, { playing: false })({
      id: 42,
      is_local: false,
      playable: false,
      path: '/music/dead.flac',
    });

    expect(deadLocal.src).toBe('');
    expect(deadWithTidalId.src).toBe('/api/playback/stream/42');
  });

  test('leftover missing_since does not block a playable local file', () => {
    const playablePath = loadPlayableLocalPath();
    expect(playablePath({
      is_local: true,
      playable: true,
      missing_since: 1700000000,
      local_path: '/music/live.flac',
    })).toBe('/music/live.flac');
  });

  test('plays a Tidal item from disk when a local path is stamped', () => {
    const audio = makeAudio();

    loadPlayTrack(audio, { playing: false })({
      id: 42,
      is_local: false,
      local_path: '/music/Paperlane.flac',
    });

    expect(audio.src).toBe('/api/playback/local?path=%2Fmusic%2FPaperlane.flac');
  });

  test('loads a selected local source after installing the readiness listener', () => {
    const calls = [];
    const state = { playing: false };
    const audio = {
      src: '',
      muted: false,
      pause: () => calls.push('pause'),
      addEventListener: eventName => calls.push(eventName),
      load: () => {
        expect(state.playing).toBe(true);
        calls.push('load');
      },
      play: () => Promise.resolve(),
    };
    const playTrack = loadPlayTrack(audio, state);

    playTrack({ is_local: true, local_path: '/music/local track.flac' });

    expect(audio.src).toBe('/api/playback/local?path=%2Fmusic%2Flocal%20track.flac');
    expect(calls).toEqual(['pause', 'canplay', 'load']);
  });

  test('preloads a path-only local queue entry without a Tidal stream', () => {
    const state = {
      queue: [{ id: 1 }, { id: 2, is_local: true, path: '/music/preload.flac' }],
      queueIndex: 0,
      repeat: 'off',
    };
    const { preloadAudio, preloadNext } = loadPreloadNext(state);

    preloadNext();

    expect(preloadAudio.src).toBe('/api/playback/local?path=%2Fmusic%2Fpreload.flac');
  });

  test('restores a path-only local track without a Tidal stream', () => {
    const current = { id: 3, key: 'favorite', is_local: true, path: '/music/resume.flac' };
    const { audio, restorePosition } = loadRestorePosition(
      { queue: [current], queueIndex: 0 },
      { key: 'favorite', time: 42 },
    );

    restorePosition();

    expect(audio.src).toBe('/api/playback/local?path=%2Fmusic%2Fresume.flac');
  });

  test('repeat one preserves the current queue and position', () => {
    const queue = [{ name: 'First' }, { name: 'Current' }, { name: 'Last' }];
    const state = { repeat: 'all', queue, queueIndex: 1 };
    const toggleRepeat = loadRepeatHandler(state);

    toggleRepeat();

    expect(state.repeat).toBe('one');
    expect(state.queue).toEqual(queue);
    expect(state.queueIndex).toBe(1);
  });

  test('play starts a restored queue when no resume position supplied a source', () => {
    const current = { name: 'Restored track', is_local: true };
    const state = { playing: false, queue: [current], queueIndex: 0 };
    const audio = {
      src: '',
      paused: true,
      play: () => Promise.resolve(),
      pause: () => {},
    };
    let startedTrack = null;
    const clickPlay = loadPlayButtonHandler(audio, state, track => {
      startedTrack = track;
    });

    clickPlay();

    expect(startedTrack).toBe(current);
  });

  test('play after a playback error reloads the current song at the last known position', () => {
    const current = { name: 'Recovered track', is_local: true, local_path: '/music/recovered.flac' };
    const state = { playing: false, queue: [current], queueIndex: 0 };
    const audio = {
      src: '/api/playback/local?path=%2Fmusic%2Frecovered.flac',
      error: { code: 2 },
      play: () => { throw new Error('play must not be called on a failed element'); },
      pause: () => {},
    };
    const started = [];
    const clickPlay = loadPlayButtonHandler(audio, state, (track, startAt) => {
      started.push([track, startAt]);
    }, { lastPlaybackTime: 37.5 });

    clickPlay();

    expect(started).toEqual([[current, 37.5]]);
  });

  test('play rejection puts the button back to paused', async () => {
    const state = { playing: false, queue: [{ name: 'Rejected track' }], queueIndex: 0 };
    const audio = {
      src: '/api/playback/local?path=%2Fmusic%2Frejected.flac',
      error: null,
      play: () => Promise.reject(new Error('NotSupportedError')),
      pause: () => {},
    };
    const buttonStates = [];
    const clickPlay = loadPlayButtonHandler(audio, state, () => {}, {
      updatePlayButton: () => buttonStates.push(state.playing),
    });

    clickPlay();
    expect(state.playing).toBe(true);
    await Promise.resolve();
    await Promise.resolve();

    expect(state.playing).toBe(false);
    expect(buttonStates).toEqual([true, false]);
  });

  test('reloading a track resumes at the requested position', async () => {
    const handlers = {};
    const state = { playing: false };
    const audio = {
      src: '',
      muted: false,
      currentTime: 0,
      pause: () => {},
      load: () => {},
      addEventListener: (name, fn) => { handlers[name] = fn; },
      play: () => Promise.resolve(),
    };
    const playTrack = loadPlayTrack(audio, state);

    playTrack({ is_local: true, local_path: '/music/resume.flac' }, 42);
    handlers.canplay();
    await Promise.resolve();

    expect(audio.currentTime).toBe(42);
  });

  test('a rejected canplay play resets the button to paused', async () => {
    const handlers = {};
    const buttonStates = [];
    const state = { playing: false };
    const audio = {
      src: '',
      muted: false,
      currentTime: 0,
      pause: () => {},
      load: () => {},
      addEventListener: (name, fn) => { handlers[name] = fn; },
      play: () => Promise.reject(new Error('NotSupportedError')),
    };
    const playTrack = loadPlayTrack(audio, state, {
      updatePlayButton: () => buttonStates.push(state.playing),
    });

    playTrack({ is_local: true, local_path: '/music/reject.flac' });
    handlers.canplay();
    await Promise.resolve();
    await Promise.resolve();

    expect(state.playing).toBe(false);
    expect(buttonStates).toEqual([true, false]);
  });

  test('media keys route play and pause through the Play button', () => {
    const calls = [];
    const btnPlay = { click: () => calls.push('btnPlay') };
    const state = { playing: false };
    const handlers = loadMediaSessionHandlers({
      btnPlay,
      btnPrev: { click: () => {} },
      btnNext: { click: () => {} },
      audio: { currentTime: 0 },
      state,
    });

    handlers.play();
    expect(calls).toEqual(['btnPlay']);

    state.playing = true;
    handlers.play();
    expect(calls).toEqual(['btnPlay']);

    handlers.pause();
    expect(calls).toEqual(['btnPlay', 'btnPlay']);
  });

  test('keyboard play shortcut clicks the Play button', () => {
    expect(playerSource).toContain('btnPlay.addEventListener(\'click\', _togglePlayback);');
    expect(playerSource).toMatch(/case 'Space':[\s\S]*?case 'KeyK':[\s\S]*?btnPlay\.click\(\);/);
  });

  test('queue prevents removing the active track', () => {
    expect(playerSource).toContain('remove.disabled = i === state.queueIndex;');
  });

  test('upgrade results keep distinct high-resolution quality descriptions', () => {
    const qualityDescriptions = {
      '44100Hz/24bit': '44100Hz/24bit · Hi-Res',
      HI_RES_LOSSLESS: 'Hi-Res Lossless · 24-bit FLAC',
    };
    const qualityJump = loadUpgradeQualityJump(quality => qualityDescriptions[quality]);

    expect(qualityJump({
      current_quality: '44100Hz/24bit',
      available_quality: 'HI_RES_LOSSLESS',
    })).toBe('44100Hz/24bit · Hi-Res → Hi-Res Lossless · 24-bit FLAC');
  });

  test('upgrade jump does not present stored AAC Hz/bit as CD lossless', () => {
    const qualityJump = loadUpgradeQualityJump((q, fmt, codec) => {
      if ((codec || '').toLowerCase() === 'aac') return 'aac · Lossy';
      if (q === 'HI_RES_LOSSLESS') return 'Hi-Res Lossless · 24-bit FLAC';
      return q;
    });

    expect(qualityJump({
      current_quality: '44100Hz/16bit',
      current_format: 'M4A',
      current_codec: 'aac',
      available_quality: 'HI_RES_LOSSLESS',
    })).toBe('aac · Lossy → Hi-Res Lossless · 24-bit FLAC');
  });

  test('presents a connected Tidal session as ready', () => {
    const { api, storage } = makeSessionStorage();
    const helpers = loadTidalStatusHelpers(api);

    expect(helpers._tidalStatusPresentation({
      logged_in: true,
      auth_state: 'credentials_ready',
    })).toEqual({ label: 'connected', dot: '' });
    expect(helpers._tidalStatusPresentation({
      logged_in: true,
      auth_state: 'credentials_ready',
      username: 'Ada',
    })).toEqual({ label: 'Ada', dot: '' });

    helpers._setRemotePlaybackUnavailable(true);
    expect(helpers._tidalStatusPresentation({ logged_in: false, auth_state: 'expired' }))
      .toEqual({ label: 'connection expired', dot: 'disconnected' });
    expect(helpers._tidalStatusPresentation({ logged_in: false, auth_state: 'not_configured' }))
      .toEqual({ label: 'log in', dot: 'disconnected' });
    expect(helpers._tidalStatusPresentation({ logged_in: false, auth_state: 'unavailable' }))
      .toEqual({ label: 'connection unavailable', dot: 'disconnected' });
  });

  test('clears stale remote playback state after login succeeds', async () => {
    const calls = [];
    const handleLoginSuccess = loadLoginSuccessHandler({
      clearRemote: value => calls.push(['clearRemote', value]),
      clearNeedsAttentionToast: () => calls.push(['clearNeedsAttentionToast']),
      refreshStatusLights: () => calls.push(['refreshStatusLights']),
      checkBanners: async () => calls.push(['checkBanners']),
      refreshSearch: async () => calls.push(['refreshSearch']),
      toast: (message, kind) => calls.push(['toast', message, kind]),
    });

    await handleLoginSuccess();

    expect(calls[0]).toEqual(['clearRemote', false]);
    expect(calls[1]).toEqual(['clearNeedsAttentionToast']);
  });

  test('refresh helper updates sidebar and open settings auth status', () => {
    const settingsAuth = { id: 'settings-auth-status' };
    const calls = [];
    const refresh = loadTidalStatusRefresh(
      { getElementById: id => id === 'settings-auth-status' ? settingsAuth : null },
      () => calls.push('sidebar'),
      element => calls.push(element),
    );

    expect(refresh).not.toBeNull();
    refresh();

    expect(calls).toEqual(['sidebar', settingsAuth]);
  });

  test('remote media events refresh status while local events leave it unchanged', async () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const remoteState = { playing: true, queue: [{ id: 1, is_local: false }], queueIndex: 0 };
    const refreshCalls = [];
    const remote = loadPlaybackStatusEvents(remoteState, sessionStorage, () => refreshCalls.push('refresh'));

    remote.events.error();
    await flushAsync();
    expect(storage.get('remotePlaybackUnavailable')).toBe('true');
    expect(refreshCalls).toEqual(['refresh']);
    expect(loadTidalStatusHelpers(sessionStorage)._tidalStatusPresentation({
      logged_in: true,
      auth_state: 'credentials_ready',
    })).toEqual({ label: 'playback unavailable', dot: 'disconnected' });

    remote.events.play();
    expect(storage.has('remotePlaybackUnavailable')).toBe(false);
    expect(refreshCalls).toEqual(['refresh', 'refresh']);
    expect(loadTidalStatusHelpers(sessionStorage)._tidalStatusPresentation({
      logged_in: true,
      auth_state: 'credentials_ready',
    })).toEqual({ label: 'connected', dot: '' });

    storage.set('remotePlaybackUnavailable', 'true');
    const localState = { playing: true, queue: [{ id: 2, is_local: true, name: 'Local' }], queueIndex: 0 };
    const localRefreshCalls = [];
    const local = loadPlaybackStatusEvents(localState, sessionStorage, () => localRefreshCalls.push('refresh'));
    local.events.error();
    local.events.play();

    expect(storage.get('remotePlaybackUnavailable')).toBe('true');
    expect(localRefreshCalls).toEqual([]);
  });

  test('local GET failure on a dead indexed path does not mark Tidal unavailable', () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const refreshCalls = [];
    const toasts = [];
    const loaded = loadPlaybackStatusEvents(
      { playing: true, queue: [{ is_local: false, playable: false, path: '/music/dead.flac' }], queueIndex: 0 },
      sessionStorage,
      () => refreshCalls.push('refresh'),
      { toast: (msg) => toasts.push(msg) },
    );
    loaded.audio.src = '/api/playback/local?path=%2Fmusic%2Fdead.flac';
    loaded.events.error();

    expect(storage.get('remotePlaybackUnavailable')).toBeUndefined();
    expect(refreshCalls).toEqual([]);
    expect(toasts.some(msg => String(msg).includes('Tidal stream unavailable'))).toBe(false);
  });

  test('reports aggregate local failures as local file access failures', () => {
    expect(playerSource).toContain("toast('Multiple local files failed \\u2014 check file access', 'error');");
  });

  test('202 and 409 poll reconcile then retry the same local track', async () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const track = { is_local: true, name: 'Song', local_path: '/music/song.wav' };
    const state = { playing: true, queue: [track, { is_local: true, name: 'Next' }], queueIndex: 0 };
    const playCalls = [];
    const polls = [];
    const toasts = [];
    const skips = [];
    let probes = 0;
    const { events } = loadPlaybackStatusEvents(state, sessionStorage, () => {}, {
      playTrack: (item) => playCalls.push(item),
      api: async (path) => {
        polls.push(path);
        return { done: true, reconciling: false };
      },
      fetch: async () => ({ status: ++probes === 1 ? 202 : 200 }),
      toast: (msg) => toasts.push(msg),
      setTimeout: (fn) => skips.push(fn),
    });

    events.error();
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(playCalls).toEqual([track]);
    expect(polls).toContain('/library/reconcile/status');
    expect(probes).toBe(2);
    expect(state.queueIndex).toBe(0);
    expect(skips).toEqual([]);
    expect(toasts).toEqual([]);
  });

  test('heal retry does not loop when the file is still missing after poll', async () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const track = { is_local: true, name: 'Song', local_path: '/music/song.wav' };
    const next = { is_local: true, name: 'Next', local_path: '/music/next.wav' };
    const state = { playing: true, queue: [track, next], queueIndex: 0 };
    const playCalls = [];
    const { events } = loadPlaybackStatusEvents(state, sessionStorage, () => {}, {
      playTrack: (item) => playCalls.push(item),
      api: async () => ({ done: true, reconciling: false }),
      fetch: async () => ({ status: 202 }),
      setTimeout: (fn) => fn(),
    });

    events.error();
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(playCalls).toEqual([next]);
    expect(state.queueIndex).toBe(1);
  });

  test('a second error after a 200 heal retry skips', async () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const track = { is_local: true, name: 'Broken', local_path: '/music/broken.wav' };
    const next = { is_local: true, name: 'Next', local_path: '/music/next.wav' };
    const state = { playing: true, queue: [track, next], queueIndex: 0 };
    const playCalls = [];
    const { events } = loadPlaybackStatusEvents(state, sessionStorage, () => {}, {
      playTrack: (item) => playCalls.push(item),
      fetch: async () => ({ status: 200 }),
      setTimeout: (fn) => fn(),
    });

    events.error();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(playCalls).toEqual([track]);

    events.error();
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(playCalls).toEqual([track, next]);
    expect(state.queueIndex).toBe(1);
  });

  test('heal retry does not restart a track after the user moves on', async () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const track = { is_local: true, name: 'Song', local_path: '/music/song.wav' };
    const next = { is_local: true, name: 'Next', local_path: '/music/next.wav' };
    const state = { playing: true, queue: [track, next], queueIndex: 0 };
    const playCalls = [];
    const { events } = loadPlaybackStatusEvents(state, sessionStorage, () => {}, {
      playTrack: (item) => playCalls.push(item),
      api: async () => {
        state.queueIndex = 1;
        return { done: true, reconciling: false };
      },
      fetch: async () => ({ status: 202 }),
      setTimeout: (fn) => fn(),
    });

    events.error();
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(playCalls).toEqual([]);
    expect(state.queueIndex).toBe(1);
  });

  test('403 after a completed heal may skip the local track', async () => {
    const { api: sessionStorage, storage } = makeSessionStorage();
    const track = { is_local: true, name: 'Gone', local_path: '/music/gone.wav' };
    const next = { is_local: true, name: 'Next' };
    const state = { playing: true, queue: [track, next], queueIndex: 0 };
    const playCalls = [];
    const toasts = [];
    const { events } = loadPlaybackStatusEvents(state, sessionStorage, () => {}, {
      playTrack: (item) => playCalls.push(item),
      fetch: async () => ({ status: 403 }),
      toast: (msg) => toasts.push(msg),
      setTimeout: (fn) => fn(),
    });

    events.error();
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(playCalls).toEqual([next]);
    expect(state.queueIndex).toBe(1);
    expect(toasts.some((msg) => String(msg).includes('unavailable'))).toBe(true);
  });

  function makeStorageWaitHarness(extras = {}) {
    const sessionStorage = {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    };
    const track = { is_local: true, name: 'Song', local_path: '/music/folder-a/song.wav' };
    const next = { is_local: true, name: 'Next', local_path: '/music/folder-a/next.wav' };
    const state = { playing: true, queue: [track, next], queueIndex: 0 };
    const timers = [];
    const messages = [];
    const playCalls = [];
    const apiCalls = [];
    const folders = extras.folders || [{ path: '/music/folder-a', online: extras.online || false }];
    let now = extras.now || 0;
    const loaded = loadPlaybackStatusEvents(state, sessionStorage, () => {}, {
      playTrack: (item, startAt) => playCalls.push([item, startAt]),
      api: async (path) => {
        apiCalls.push(path);
        return { folders };
      },
      fetch: async () => ({ status: 503 }),
      toastSticky: (el) => {
        const entry = { el, removed: false };
        messages.push(entry);
        el.remove = () => { entry.removed = true; };
        return el;
      },
      setTimeout: (fn, ms) => {
        const timer = { fn, ms, cleared: false, ran: false };
        timers.push(timer);
        return timer;
      },
      clearTimeout: (timer) => { if (timer) timer.cleared = true; },
      lastPlaybackTime: extras.lastPlaybackTime || 0,
      Date: { now: () => now },
    });
    return {
      loaded, state, track, next, timers, messages, playCalls, apiCalls,
      setOnline: (value) => { folders.forEach((f) => { f.online = value; }); },
      advance: (ms) => { now += ms; },
      pendingTimers: () => timers.filter((t) => !t.cleared && !t.ran),
      runTimer: async () => {
        const timer = timers.filter((t) => !t.cleared && !t.ran).pop();
        if (!timer) throw new Error('no timer to run');
        timer.ran = true;
        timer.fn();
        for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0));
      },
    };
  }

  async function flushAsync() {
    for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0));
  }

  test('storage_offline waits on the same song and resumes at the remembered second', async () => {
    const h = makeStorageWaitHarness({ lastPlaybackTime: 42 });
    h.loaded.events.error();
    await flushAsync();

    expect(h.playCalls).toEqual([]);
    expect(h.state.queueIndex).toBe(0);
    expect(h.state.playing).toBe(false);
    expect(h.messages).toHaveLength(1);
    expect(h.messages[0].el.text).toBe('Music folder is offline. Waiting for it to come back.');

    await h.runTimer();
    await h.runTimer();
    await h.runTimer();
    await h.runTimer();
    expect(h.timers.map((t) => t.ms)).toEqual([2000, 4000, 8000, 15000, 15000]);
    expect(h.playCalls).toEqual([]);

    h.setOnline(true);
    await h.runTimer();

    expect(h.apiCalls.every((path) => path === '/library/storage')).toBe(true);
    expect(h.messages[0].removed).toBe(true);
    expect(h.playCalls).toEqual([[h.track, 42]]);
  });

  test('storage wait stops asking after 10 minutes and stays paused', async () => {
    const h = makeStorageWaitHarness({ lastPlaybackTime: 30 });
    h.loaded.events.error();
    await flushAsync();
    expect(h.timers).toHaveLength(1);

    let elapsed = 0;
    while (h.pendingTimers().length > 0 && elapsed < 11 * 60 * 1000) {
      const timer = h.pendingTimers()[h.pendingTimers().length - 1];
      h.advance(timer.ms);
      elapsed += timer.ms;
      await h.runTimer();
    }

    expect(h.apiCalls.length).toBeGreaterThan(0);
    expect(h.messages[0].removed).toBe(true);
    expect(h.state.playing).toBe(false);
    expect(h.pendingTimers()).toHaveLength(0);
    expect(h.playCalls).toEqual([]);
  });

  test('storage wait follows only the folder that holds the song', async () => {
    const h = makeStorageWaitHarness({
      lastPlaybackTime: 12,
      folders: [
        { path: '/music/folder-a', online: false },
        { path: '/music/folder-b', online: true },
      ],
    });
    h.state.queue[0].local_path = '/music/folder-b/song.wav';
    h.loaded.events.error();
    await flushAsync();
    expect(h.messages).toHaveLength(1);

    await h.runTimer();

    expect(h.messages[0].removed).toBe(true);
    expect(h.playCalls).toEqual([[h.state.queue[0], 12]]);
  });

  test('a song on an offline folder waits while another folder is online', async () => {
    const h = makeStorageWaitHarness({
      lastPlaybackTime: 9,
      folders: [
        { path: '/music/folder-a', online: false },
        { path: '/music/folder-b', online: true },
      ],
    });
    h.loaded.events.error();
    await flushAsync();

    await h.runTimer();

    expect(h.playCalls).toEqual([]);
    expect(h.messages).toHaveLength(1);
    expect(h.messages[0].removed).toBe(false);
  });

  test('play during the storage wait starts at the remembered second', () => {
    const current = { name: 'Waiting', is_local: true, local_path: '/music/wait.flac' };
    const state = { playing: false, queue: [current], queueIndex: 0 };
    const started = [];
    let cancelled = 0;
    const clickPlay = loadPlayButtonHandler(
      { src: '/api/playback/local?path=%2Fmusic%2Fwait.flac', pause: () => {} },
      state,
      (track, startAt) => started.push([track, startAt]),
      {
        lastPlaybackTime: 0,
        storageWait: { token: 1, track: current, resumeAt: 58 },
        cancelStorageWait: () => { cancelled++; },
      },
    );

    clickPlay();

    expect(cancelled).toBe(1);
    expect(started).toEqual([[current, 58]]);
  });

  test('explicit pause cancels the storage wait but the internal pause does not', () => {
    const match = playerSource.match(/audio\.addEventListener\('pause', \(\) => \{[\s\S]*?\n\}\);/);
    if (!match) throw new Error('pause handler not found');
    const state = { playing: true };
    const handlers = {};
    const calls = [];
    const audio = { addEventListener: (name, fn) => { handlers[name] = fn; } };
    const api = new Function(
      'audio', 'state', 'document', 'updatePlayButton', 'setWaveformPlaying',
      '_stopStallWatch', '_cancelStorageWait',
      `let _playCountLastTime = null;\nlet _storageWaitInternalPause = false;\n${match[0]}\nreturn { setInternalPause: (v) => { _storageWaitInternalPause = v; } };`,
    )(
      audio, state, { querySelectorAll: () => [] }, () => {}, () => {}, () => {},
      () => calls.push('cancel'),
    );

    api.setInternalPause(true);
    handlers.pause();
    expect(calls).toEqual([]);

    handlers.pause();
    expect(calls).toEqual(['cancel']);
  });

  test('starting another song cancels the storage wait', () => {
    const audio = makeAudio();
    let cancelled = 0;
    const playTrack = loadPlayTrack(audio, { playing: false }, {
      cancelStorageWait: () => { cancelled++; },
    });

    playTrack({ is_local: true, local_path: '/music/other.flac' });

    expect(cancelled).toBe(1);
  });

  test('Next cancels the storage wait through playTrack', () => {
    expect(playerSource).toMatch(
      /btnNext\.addEventListener\('click', \(\) => \{[\s\S]*?playTrack\(state\.queue\[state\.queueIndex\]\);/,
    );
  });

  test('resuming a waited song does not reset its play count', () => {
    const audio = makeAudio();
    const track = { is_local: true, local_path: '/music/song.flac' };
    const resets = [];
    const playTrack = loadPlayTrack(audio, { playing: false }, {
      playCountTrack: track,
      resetPlayCount: (item) => resets.push(item),
    });

    playTrack(track, 42);
    expect(resets).toEqual([]);

    playTrack(track);
    expect(resets).toEqual([track]);
  });

  test('changing tracks finishes the previous play before starting the next', () => {
    const audio = makeAudio();
    const previous = { is_local: true, local_path: '/music/previous.flac' };
    const next = { is_local: true, local_path: '/music/next.flac' };
    const events = [];
    const playTrack = loadPlayTrack(audio, { playing: false }, {
      playCountTrack: previous,
      finishPlay: keepalive => events.push(['finish', keepalive]),
      resetPlayCount: (item, source) => events.push(['reset', item, source]),
    });

    playTrack(next, 0, 'library');

    expect(events).toEqual([
      ['finish', false],
      ['reset', next, 'library'],
    ]);
  });

  test('a local song with no progress for 10 seconds checks storage and waits', async () => {
    const h = makeStorageWaitHarness({ lastPlaybackTime: 17 });
    h.loaded.audio.currentTime = 17;
    h.loaded.events.play();
    expect(h.timers.map((t) => t.ms)).toEqual([10000]);

    h.advance(10001);
    await h.runTimer();

    expect(h.apiCalls).toEqual(['/library/storage']);
    expect(h.state.playing).toBe(false);
    expect(h.messages).toHaveLength(1);
    expect(h.messages[0].el.text).toBe('Music folder is offline. Waiting for it to come back.');
  });

  test('stall check re-arms when the folder is still online', async () => {
    const h = makeStorageWaitHarness({ lastPlaybackTime: 17, online: true });
    h.loaded.audio.currentTime = 17;
    h.loaded.events.play();

    h.advance(10001);
    await h.runTimer();

    expect(h.apiCalls).toEqual(['/library/storage']);
    expect(h.state.playing).toBe(true);
    expect(h.messages).toEqual([]);
    expect(h.pendingTimers().map((t) => t.ms)).toEqual([10000]);
  });

  function makeRemoteErrorHarness(extras = {}) {
    const sessionStorage = makeSessionStorage().api;
    const queue = extras.queue || [
      { id: 71, name: 'Remote Song' },
      { id: 72, name: 'Next' },
    ];
    const state = { playing: true, queue, queueIndex: extras.queueIndex || 0 };
    const timers = [];
    const playCalls = [];
    const toasts = [];
    const sticky = [];
    const loginCalls = [];
    const refreshCalls = [];
    const loaded = loadPlaybackStatusEvents(state, sessionStorage, () => refreshCalls.push('refresh'), {
      playTrack: (item, startAt) => playCalls.push([item, startAt]),
      fetch: async () => ({
        status: extras.status || 503,
        json: async () => ({ reason: extras.reason || 'network' }),
      }),
      toast: (msg) => toasts.push(msg),
      toastSticky: (el) => { sticky.push(el); return el; },
      triggerLogin: () => loginCalls.push('connect'),
      setTimeout: extras.setTimeout || ((fn, ms) => { timers.push({ fn, ms }); }),
      lastPlaybackTime: extras.lastPlaybackTime || 0,
    });
    return { loaded, state, queue, timers, playCalls, toasts, sticky, loginCalls, refreshCalls };
  }

  test('network error retries once after 2 seconds from the remembered second', async () => {
    const h = makeRemoteErrorHarness({ reason: 'network', status: 503, lastPlaybackTime: 42 });

    h.loaded.events.error();
    await flushAsync();

    expect(h.playCalls).toEqual([]);
    expect(h.state.queueIndex).toBe(0);
    expect(h.timers.map((t) => t.ms)).toEqual([2000]);
    expect(h.toasts).toEqual([]);

    h.timers[0].fn();
    expect(h.playCalls).toEqual([[h.queue[0], 42]]);

    h.loaded.events.error();
    await flushAsync();

    expect(h.timers).toHaveLength(1);
    expect(h.toasts).toEqual(['Tidal stream unavailable \u2014 check your connection']);
  });

  test('needs_attention keeps the place and offers Connect', async () => {
    const h = makeRemoteErrorHarness({ reason: 'needs_attention', status: 401, lastPlaybackTime: 55 });

    h.loaded.events.error();
    await flushAsync();

    expect(h.state.queueIndex).toBe(0);
    expect(h.state.playing).toBe(false);
    expect(h.refreshCalls).toEqual(['refresh']);
    expect(h.toasts).toEqual([]);
    expect(h.sticky).toHaveLength(1);
    expect(h.sticky[0].text).toBe('Session needs attention. Sign in to keep listening.');
    expect(h.sticky[0].child.text).toBe('Connect');
    h.sticky[0].child.onclick();
    expect(h.loginCalls).toEqual(['connect']);
  });

  test('track_unavailable skips to the next song and stops after 3 in a row', async () => {
    const h = makeRemoteErrorHarness({
      reason: 'track_unavailable',
      status: 404,
      setTimeout: (fn) => fn(),
      queue: [
        { id: 91, name: 'First' },
        { id: 92, name: 'Second' },
        { id: 93, name: 'Third' },
        { id: 94, name: 'Fourth' },
      ],
    });

    h.loaded.events.error();
    await flushAsync();
    h.loaded.events.error();
    await flushAsync();
    h.loaded.events.error();
    await flushAsync();

    expect(h.playCalls.map(([item]) => item)).toEqual([h.queue[1], h.queue[2]]);
    expect(h.state.queueIndex).toBe(2);
    expect(h.toasts).toContain('Multiple songs unavailable');
  });

  test('remote unavailable songs do not count as local file failures', async () => {
    const h = makeRemoteErrorHarness({
      reason: 'track_unavailable',
      status: 404,
      setTimeout: (fn) => fn(),
      queue: [
        { id: 101, name: 'Remote One' },
        { id: 102, name: 'Remote Two' },
        { id: 103, name: 'Local Three', is_local: true, local_path: '/music/three.wav' },
      ],
    });
    h.loaded.events.error();
    await flushAsync();
    h.loaded.events.error();
    await flushAsync();
    h.loaded.audio.src = '/api/playback/local?path=%2Fmusic%2Fthree.wav';
    h.loaded.events.error();
    await flushAsync();

    expect(h.toasts).not.toContain('Multiple local files failed \u2014 check file access');
    expect(h.toasts).toContain('Local Three unavailable');
  });
});

describe('recent history sync decisions', () => {
  test('normalizes positive server epoch seconds to browser milliseconds', async () => {
    const recentlyPlayed = [];
    const syncRecentFromServer = loadRecentSync(recentlyPlayed, async () => ({
      tracks: [{ id: 'server-seconds', played_at: 1_700_000_000 }],
    }));

    await syncRecentFromServer();

    expect(recentlyPlayed[0].played_at).toBe(1_700_000_000_000);
  });

  test('leaves server millisecond timestamps at the boundary unchanged', async () => {
    const recentlyPlayed = [];
    const syncRecentFromServer = loadRecentSync(recentlyPlayed, async () => ({
      tracks: [{ id: 'server-milliseconds', played_at: 10_000_000_000 }],
    }));

    await syncRecentFromServer();

    expect(recentlyPlayed[0].played_at).toBe(10_000_000_000);
  });

  test('Home navigation is not gated on /home/recent', async () => {
    let navigated = null;
    let resolveRecent;
    const recentHang = new Promise((resolve) => {
      resolveRecent = resolve;
    });

    const initApp = loadInitApp({
      _syncRecentFromServer: () => recentHang,
      navigate: (view) => {
        navigated = view;
      },
    });

    const pending = initApp();
    await Promise.resolve();
    await Promise.resolve();

    expect(navigated).toBe('home');

    resolveRecent();
    await pending;
  });

  test('keeps the actually newer duplicate after normalizing server timestamps', async () => {
    const recentlyPlayed = [{ id: 'duplicate', source: 'browser', played_at: 1_699_999_900_000 }];
    const syncRecentFromServer = loadRecentSync(recentlyPlayed, async () => ({
      tracks: [{ id: 'duplicate', source: 'server', played_at: 1_700_000_000 }],
    }));

    await syncRecentFromServer();

    expect(recentlyPlayed).toEqual([
      { id: 'duplicate', source: 'server', played_at: 1_700_000_000_000 },
    ]);
  });
});

describe('waveform fetch gating', () => {
  function captureFetch() {
    const calls = [];
    const fetchFn = (url) => {
      calls.push(url);
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ peaks: [0.2, 0.4], hires: [0.1, 0.8] }),
      });
    };
    const generated = [];
    const generateWaveform = (...args) => generated.push(args);
    return { calls, generated, fetchWaveform: loadFetchWaveform(fetchFn, generateWaveform) };
  }

  test('fetches peaks+hires for any playable local path key, not is_local+local_path only', () => {
    const cases = [
      { is_local: true, local_path: '/library/any-artist/any-album/track-a.flac' },
      { is_local: true, path: '/library/any-artist/any-album/track-b.flac' },
      { path: '/library/any-artist/any-album/track-c.flac' },
      { local_path: '/library/any-artist/any-album/track-d.flac' },
      { is_local: false, path: '/library/any-artist/any-album/track-e.flac' },
    ];

    for (const track of cases) {
      const { calls, generated, fetchWaveform } = captureFetch();
      fetchWaveform(track);
      const expected = track.local_path || track.path;
      expect(calls).toEqual([
        '/api/playback/waveform?path=' + encodeURIComponent(expected),
      ]);
      expect(generated).toEqual([]);
    }
  });

  test('does not fetch when there is no playable local file path', () => {
    const skipped = [
      null,
      { is_local: true },
      { is_local: true, local_path: '', path: '' },
      { id: 99, is_local: false, name: 'Remote only' },
    ];

    for (const track of skipped) {
      const { calls, generated, fetchWaveform } = captureFetch();
      fetchWaveform(track);
      expect(calls).toEqual([]);
      expect(generated).toEqual([[]]);
    }
  });
});

describe('waveform pulse loop', () => {
  test('without hires, the loop sweeps played classes but does not pulse scaleY', () => {
    const bars = [makeWfBar(0.80), makeWfBar(0.60), makeWfBar(0.40), makeWfBar(0.20)];
    const before = bars.map(bar => bar.style.transform);
    const loop = loadWfLoop({
      audio: { currentTime: 5, duration: 10 },
      bars,
      hires: null,
    });

    loop();

    expect(bars.map(bar => bar.style.transform)).toEqual(before);
    expect(bars[0].classList.added.has('wf-played')).toBe(true);
    expect(bars[1].classList.added.has('wf-played')).toBe(true);
    expect(bars[2].classList.added.has('wf-active')).toBe(true);
    expect(bars[3].classList.added.has('wf-played')).toBe(false);
  });

  test('with hires, playing modulates scaleY so the waveform breathes', () => {
    const bars = [makeWfBar(0.80), makeWfBar(0.60), makeWfBar(0.40), makeWfBar(0.20)];
    const before = bars.map(bar => bar.style.transform);
    const hires = new Array(20).fill(0);
    hires[10] = 1;
    const loop = loadWfLoop({
      audio: { currentTime: 5, duration: 10 },
      bars,
      hires,
    });

    loop();

    const after = bars.map(bar => bar.style.transform);
    expect(after).not.toEqual(before);
    expect(bars[2].style.transform).not.toBe(before[2]);
    expect(bars[2].classList.added.has('wf-active')).toBe(true);
  });
});

function loadOpenExternal({ invoke, open, toast }) {
  const helperSource = playerSource.match(/function _openExternal\(url\) \{[\s\S]*?\n\}/);
  if (!helperSource) throw new Error('_openExternal not found');

  const window = { open };
  if (invoke) window.__TAURI__ = { core: { invoke } };
  return new Function(
    'window', '_isTauri', 'toast',
    `${helperSource[0]}\nreturn _openExternal;`,
  )(window, () => !!invoke, toast);
}

describe('opening external links', () => {
  const url = 'https://github.com/alfdav/music-dl/releases/tag/v1.8.2';

  test('desktop asks for the default browser without naming a program', async () => {
    const calls = [];
    const openExternal = loadOpenExternal({
      invoke: async (cmd, args) => { calls.push([cmd, args]); },
      open: () => { throw new Error('window.open is a no-op in the desktop app'); },
      toast: () => { throw new Error('unexpected toast'); },
    });

    await openExternal(url);

    // The shell plugin rejects any unknown program name, including ''.
    expect(calls).toEqual([['plugin:shell|open', { path: url }]]);
  });

  test('desktop shows the link when the browser cannot be opened', async () => {
    const toasts = [];
    const openExternal = loadOpenExternal({
      invoke: async () => { throw new Error('denied'); },
      open: () => { throw new Error('window.open is a no-op in the desktop app'); },
      toast: (message, type) => toasts.push([message, type]),
    });

    await openExternal(url);

    expect(toasts).toHaveLength(1);
    expect(toasts[0][0]).toContain(url);
    expect(toasts[0][1]).toBe('error');
  });

  test('web opens a new tab', () => {
    const opened = [];
    const openExternal = loadOpenExternal({
      open: (...args) => opened.push(args),
      toast: () => {},
    });

    openExternal(url);

    expect(opened).toEqual([[url, '_blank']]);
  });
});

function loadLoginStateMachine() {
  const helperSource = playerSource.match(
    /const _LOGIN_TRANSITIONS = \{[\s\S]*?\n\};\n\nfunction _loginNextState\(current, next\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('login state machine helpers not found');
  return new Function(`${helperSource[0]}\nreturn { _LOGIN_TRANSITIONS, _loginNextState };`)();
}

function loadRefreshStatusLights({ loginState, authData }) {
  const helperSource = playerSource.match(
    /async function refreshStatusLights\(\) \{[\s\S]*?\n\}\n/,
  );
  if (!helperSource) throw new Error('refreshStatusLights not found');

  const children = [];
  const tidalEl = {
    style: {},
    onclick: 'stale-handler',
    firstChild: null,
    appendChild(node) { children.push(node); },
    removeChild() {},
  };
  const documentStub = {
    createTextNode(text) { return { text }; },
    getElementById(id) {
      if (id === 'connection-tidal') return tidalEl;
      return null;
    },
  };
  const h = (tag, props) => ({ tag, ...props });
  const calls = [];
  const triggerLoginStub = function triggerLogin() {};
  const fn = new Function(
    'api',
    'document',
    'h',
    '_tidalStatusPresentation',
    '_renderAccountQualityChip',
    '_renderLoginPendingLight',
    'triggerLogin',
    '_loginState',
    `${helperSource[0]}\nreturn refreshStatusLights;`,
  )(
    async () => authData,
    documentStub,
    h,
    () => ({ label: 'log in', dot: 'disconnected' }),
    () => {},
    el => calls.push(['pendingLight', el]),
    triggerLoginStub,
    loginState,
  );

  return { fn, tidalEl, children, calls, triggerLoginStub };
}

describe('login state machine', () => {
  test('mirrors server transitions and includes timeout', () => {
    const { _LOGIN_TRANSITIONS, _loginNextState } = loadLoginStateMachine();
    expect(_LOGIN_TRANSITIONS.pending).toContain('timeout');
    expect(_loginNextState('idle', 'pending')).toBe('pending');
    expect(_loginNextState('pending', 'success')).toBe('success');
    expect(_loginNextState('pending', 'failed')).toBe('failed');
    expect(_loginNextState('pending', 'timeout')).toBe('timeout');
    expect(_loginNextState('pending', 'idle')).toBe('idle');
    expect(_loginNextState('timeout', 'idle')).toBe('idle');
    expect(_loginNextState('idle', 'timeout')).toBe(null);
    expect(_loginNextState('timeout', 'failed')).toBe('failed');
    expect(_loginNextState('success', 'failed')).toBe('failed');
    expect(_loginNextState('success', 'timeout')).toBe(null);
    expect(_loginNextState('bogus', 'idle')).toBe(null);
  });

  test('refreshStatusLights keeps the pending waiting light and never re-arms login', async () => {
    const { fn, tidalEl, calls, triggerLoginStub } = loadRefreshStatusLights({
      loginState: 'pending',
      authData: { logged_in: false, auth_state: 'not_configured' },
    });

    await fn();

    expect(calls).toEqual([['pendingLight', tidalEl]]);
    expect(tidalEl.onclick).not.toBe(triggerLoginStub);
  });

  test('connecting again while a login is pending shows the code again', async () => {
    const { controller, shown, requests, toasts } = loadLoginFlow({
      api: async path => {
        requests.push(path);
        return { status: 'pending', user_code: 'ABCDE', verification_uri: 'https://link.tidal.com/ABCDE' };
      },
    });

    await controller.triggerLogin();
    await controller.triggerLogin(); // the user closed the dialog and pressed Connect again

    expect(requests).toEqual(['/auth/login']);
    expect(shown).toEqual([
      ['ABCDE', 'https://link.tidal.com/ABCDE'],
      ['ABCDE', 'https://link.tidal.com/ABCDE'],
    ]);
    expect(toasts).toEqual([]);
  });

  function loadLoginFlow(deps = {}) {
    const source = playerSource.match(
      /let _loginState = 'idle';[\s\S]*?\n\}\n\nasync function _refreshSearchAfterLogin/,
    )[0].replace(/\nasync function _refreshSearchAfterLogin$/, '');
    const trigger = playerSource.match(/async function triggerLogin\(\) \{[\s\S]*?\n\}\n/)[0];
    const { _loginNextState } = loadLoginStateMachine();
    const shown = [];
    const toasts = [];
    const requests = [];
    const intervals = [];
    const cleared = [];
    const dismissed = [];
    let intervalSeq = 0;
    const controller = new Function(
      '_loginNextState', 'api', 'document', 'setInterval', 'clearInterval',
      '_showDeviceCodeModal', '_openExternal', 'toast', 'refreshStatusLights', 'console',
      '_dismissDeviceCodeModal',
      `${source}\n${trigger}\nreturn {
        triggerLogin,
        _cancelPendingLogin,
        _loginState: () => _loginState,
        _loginGeneration: () => _loginGeneration,
      };`,
    )(
      _loginNextState,
      deps.api || (async path => { requests.push(path); return { status: 'pending' }; }),
      deps.document || { getElementById: () => null },
      fn => { intervals.push(fn); return ++intervalSeq; },
      id => cleared.push(id),
      (code, uri) => shown.push([code, uri]),
      () => {},
      (message, kind) => toasts.push([message, kind]),
      () => {},
      console,
      () => { dismissed.push(true); },
    );
    return { controller, shown, toasts, requests, intervals, cleared, dismissed };
  }

  test('reset cancels a login response that resolves afterwards', async () => {
    let resolveLogin;
    const loginResponse = new Promise(resolve => { resolveLogin = resolve; });
    const { controller, shown, requests, intervals } = loadLoginFlow({
      api: async path => {
        requests.push(path);
        await loginResponse;
        return { status: 'pending', user_code: 'ABCDE', verification_uri: 'https://link.tidal.com/ABCDE' };
      },
    });

    const login = controller.triggerLogin();
    controller._cancelPendingLogin();
    resolveLogin();
    await login;

    expect(requests).toEqual(['/auth/login']);
    expect(shown).toEqual([]);
    expect(intervals).toEqual([]);
    expect(controller._loginState()).toBe('idle');
  });

  test('reset discards a poll that resolves after the reset', async () => {
    let resolveStatus;
    const statusResponse = new Promise(resolve => { resolveStatus = resolve; });
    const { controller, toasts, intervals, cleared } = loadLoginFlow({
      api: async path => {
        if (path === '/auth/login') {
          return { status: 'pending', user_code: 'ABCDE', verification_uri: 'https://link.tidal.com/ABCDE' };
        }
        if (path === '/auth/login/status') return statusResponse;
        throw new Error('unexpected request: ' + path);
      },
    });

    await controller.triggerLogin();
    expect(intervals).toHaveLength(1);
    const pollRun = intervals[0]();
    controller._cancelPendingLogin();
    resolveStatus({ status: 'timeout' });
    await pollRun;

    expect(cleared).toEqual([1]);
    expect(toasts).toEqual([]);
    expect(controller._loginState()).toBe('idle');
  });

  test('refreshStatusLights arms triggerLogin when idle and logged out', async () => {
    const { fn, tidalEl, calls, triggerLoginStub } = loadRefreshStatusLights({
      loginState: 'idle',
      authData: { logged_in: false, auth_state: 'not_configured' },
    });

    await fn();

    expect(calls).toEqual([]);
    expect(tidalEl.onclick).toBe(triggerLoginStub);
  });
});

describe('play event logging', () => {
  const streamedTrack = {
    name: 'Song One',
    artist: 'Artist One',
    album: 'Album One',
    genre: 'Rock',
    duration: 180,
    is_local: false,
    id: 42,
  };

  test('sends play_key, title, album, Tidal id and played_at', async () => {
    const sent = [];
    const log = loadPlayLogging({
      fetch: async (url, opts) => {
        sent.push({ url, headers: opts.headers, body: JSON.parse(opts.body) });
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    expect(sent).toHaveLength(1);
    expect(sent[0].url).toBe('/api/home/play');
    expect(sent[0].headers['X-CSRF-Token']).toBe('secret-1');
    expect(sent[0].body).toEqual({
      play_key: 'uuid-1',
      path: null,
      artist: 'Artist One',
      genre: 'Rock',
      duration: 180,
      title: 'Song One',
      album: 'Album One',
      tidal_id: 42,
      played_at: 1700000000,
      heard_seconds: null,
      source: 'other',
      shuffled: 0,
    });
  });

  test('sends the view the queue was built from and whether it was shuffled', async () => {
    const sent = [];
    const log = loadPlayLogging({
      state: { queueSource: 'album', shuffle: true },
      fetch: async (url, opts) => {
        sent.push(JSON.parse(opts.body));
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    expect(sent[0].source).toBe('album');
    expect(sent[0].shuffled).toBe(1);
  });

  test('an explicit source overrides the queue source', async () => {
    const sent = [];
    const log = loadPlayLogging({
      state: { queueSource: 'library', shuffle: false },
      fetch: async (url, opts) => {
        sent.push(JSON.parse(opts.body));
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack, 'lucky');
    await log._logPlayEvent(streamedTrack);

    expect(sent[0].source).toBe('lucky');
  });

  test('finishing a logged play sends the same play_key with heard_seconds', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 187 } };
    const log = loadPlayLogging({
      audio,
      fetch: async (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body), keepalive: opts.keepalive });
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);
    await log._finishPlay(false);

    expect(sent).toHaveLength(2);
    expect(sent[1].url).toBe('/api/home/play');
    expect(sent[1].body.play_key).toBe('uuid-1');
    expect(sent[1].body.heard_seconds).toBe(187);
    expect(sent[1].body.source).toBe('other');
    expect(sent[1].keepalive).toBe(false);

    await log._finishPlay(false);
    expect(sent).toHaveLength(2);
  });

  test('moving on before 30 seconds records a skip, not a play', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 9 } };
    const log = loadPlayLogging({
      audio,
      state: { queueSource: 'playlist', shuffle: false },
      fetch: async (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body) });
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._finishPlay(false);

    expect(sent).toEqual([{
      url: '/api/home/skip',
      body: {
        path: null,
        tidal_id: 42,
        artist: 'Artist One',
        title: 'Song One',
        heard_seconds: 9,
        source: 'playlist',
      },
    }]);
    expect(log._readPendingPlays()).toEqual([]);
  });

  test('a playback error is not a skip', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 4 } };
    const log = loadPlayLogging({
      audio,
      fetch: async (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body) });
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    log._setPlayFailed(true);
    await log._finishPlay(false);

    expect(sent).toEqual([]);
  });

  test('page close sends heard_seconds with keepalive', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 102 } };
    const log = loadPlayLogging({
      audio,
      fetch: async (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body), keepalive: opts.keepalive });
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);
    log._finishPlay(true);

    expect(sent[1].url).toBe('/api/home/play');
    expect(sent[1].body.play_key).toBe('uuid-1');
    expect(sent[1].body.heard_seconds).toBe(102);
    expect(sent[1].keepalive).toBe(true);
  });

  test('page close starts the keepalive fetch synchronously with the cached token', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 88 } };
    const log = loadPlayLogging({
      audio,
      csrfToken: 'cached-secret',
      fetch: (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body), headers: opts.headers, keepalive: opts.keepalive });
        return Promise.resolve({ ok: true, status: 204 });
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    log._finishPlay(true);

    expect(sent[1].url).toBe('/api/home/play');
    expect(sent[1].headers['X-CSRF-Token']).toBe('cached-secret');
    expect(sent[1].body.heard_seconds).toBe(88);
    expect(sent[1].keepalive).toBe(true);
  });

  test('page close falls back to the UI secret cookie when no token is cached', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 77 } };
    const log = loadPlayLogging({
      audio,
      csrfToken: '',
      cookieUiSecret: () => 'cookie-secret',
      fetch: (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body), headers: opts.headers, keepalive: opts.keepalive });
        return Promise.resolve({ ok: true, status: 204 });
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    log._finishPlay(true);

    expect(sent[1].headers['X-CSRF-Token']).toBe('cookie-secret');
    expect(sent[1].body.heard_seconds).toBe(77);
  });

  test('page close before 30 seconds sends nothing', async () => {
    const sent = [];
    const audio = { played: { length: 1, start: () => 0, end: () => 6 } };
    const log = loadPlayLogging({
      audio,
      fetch: async (url, opts) => {
        sent.push({ url, body: JSON.parse(opts.body) });
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._finishPlay(true);

    expect(sent).toEqual([]);
  });

  test('local tracks send their path and no Tidal id', async () => {
    const sent = [];
    const log = loadPlayLogging({
      fetch: async (url, opts) => {
        sent.push(JSON.parse(opts.body));
        return { ok: true, status: 204 };
      },
    });
    const track = {
      name: 'Local Song',
      artist: 'Artist Two',
      album: 'Local Album',
      duration: 200,
      is_local: true,
      local_path: '/music/local.flac',
    };
    log._resetPlayCount(track);
    await log._logPlayEvent(track);

    expect(sent[0].path).toBe('/music/local.flac');
    expect(sent[0].tidal_id).toBe(null);
    expect(sent[0].title).toBe('Local Song');
    expect(sent[0].album).toBe('Local Album');
  });

  test('a failed play is kept in localStorage and sent on the next play', async () => {
    let down = true;
    const sent = [];
    const log = loadPlayLogging({
      fetch: async (url, opts) => {
        sent.push(JSON.parse(opts.body));
        if (down) throw new Error('backend down');
        return { ok: true, status: 204 };
      },
    });

    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);
    expect(JSON.parse(log.store.getItem('pendingPlayEvents'))).toHaveLength(1);

    down = false;
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    expect(JSON.parse(log.store.getItem('pendingPlayEvents'))).toEqual([]);
    expect(sent.map(p => p.play_key)).toEqual(['uuid-1', 'uuid-1', 'uuid-2']);
  });

  test('a rejected play is kept in localStorage', async () => {
    const log = loadPlayLogging({
      fetch: async () => ({ ok: false, status: 500, clone: () => ({ json: async () => ({}) }) }),
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);
    expect(JSON.parse(log.store.getItem('pendingPlayEvents'))).toHaveLength(1);
  });

  test('retries once with a fresh token on a 403', async () => {
    const sent = [];
    let calls = 0;
    const log = loadPlayLogging({
      fetch: async (url, opts) => {
        calls++;
        sent.push({ token: opts.headers['X-CSRF-Token'], body: JSON.parse(opts.body) });
        if (calls === 1) {
          return {
            ok: false,
            status: 403,
            clone: () => ({
              json: async () => ({ detail: 'Forbidden: invalid or missing CSRF token' }),
            }),
          };
        }
        return { ok: true, status: 204 };
      },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    expect(sent.map(s => s.token)).toEqual(['secret-1', 'secret-2']);
    expect(log._readPendingPlays()).toEqual([]);
  });

  test('caps the pending list at 500', async () => {
    const store = makePlayStore();
    const existing = Array.from({ length: 500 }, (_, i) => ({ play_key: `old-${i}` }));
    store.setItem('pendingPlayEvents', JSON.stringify(existing));
    const log = loadPlayLogging({
      localStorage: store,
      fetch: async () => { throw new Error('backend down'); },
    });
    log._resetPlayCount(streamedTrack);
    await log._logPlayEvent(streamedTrack);

    const pending = JSON.parse(store.getItem('pendingPlayEvents'));
    expect(pending).toHaveLength(500);
    expect(pending[0].play_key).toBe('old-1');
    expect(pending[499].play_key).toBe('uuid-1');
  });

  test('ended logs the track being counted, not the queue track', () => {
    const logged = [];
    const queueTrack = { name: 'Queue Song' };
    const countedTrack = { name: 'Lucky Song' };
    const ended = loadEndedHandler({
      state: { queue: [queueTrack], queueIndex: 0, repeat: 'off', playing: true },
      playCountTrack: countedTrack,
      logPlayEvent: track => logged.push(track),
    });
    ended();
    expect(logged).toEqual([countedTrack]);
  });

  test('repeat one restarts the track being counted', () => {
    const logged = [];
    const played = [];
    const queueTrack = { name: 'Queue Song' };
    const countedTrack = { name: 'Lucky Song' };
    const ended = loadEndedHandler({
      state: { queue: [queueTrack], queueIndex: 0, repeat: 'one', playing: true },
      playCountTrack: countedTrack,
      logPlayEvent: track => logged.push(track),
      playTrack: track => played.push(track),
    });
    ended();
    expect(logged).toEqual([countedTrack]);
    expect(played).toEqual([countedTrack]);
  });

  test('ended logs the play and reports heard seconds', () => {
    const logged = [];
    const finished = [];
    const countedTrack = { name: 'Ended Song' };
    const ended = loadEndedHandler({
      state: { queue: [countedTrack], queueIndex: 0, repeat: 'off', playing: true },
      playCountTrack: countedTrack,
      logPlayEvent: track => logged.push(track),
      finishPlay: keepalive => finished.push(keepalive),
    });
    ended();
    expect(logged).toEqual([countedTrack]);
    expect(finished).toEqual([false]);
  });
});

function loadHomeInsightFanOpen() {
  const helperSource = playerSource.match(/function _homeInsightFanOpen\(\) \{[\s\S]*?\n\}/);
  if (!helperSource) throw new Error('home insight fan guard not found');
  return new Function('document', `${helperSource[0]}\nreturn _homeInsightFanOpen;`);
}

describe('home insight fan keyboard guard', () => {
  test('arrow keys do not reach the player while the fan is open', () => {
    const open = loadHomeInsightFanOpen()({
      querySelector: (selector) => (selector === '.home-fan-overlay' ? {} : null),
    });
    const closed = loadHomeInsightFanOpen()({
      querySelector: () => null,
    });
    expect(open()).toBe(true);
    expect(closed()).toBe(false);

    const handler = playerSource.split("document.addEventListener('keydown'")[1] || '';
    expect(handler).toMatch(/if \(_homeInsightFanOpen\(\)\) return;/);
    expect(handler.indexOf('_homeInsightFanOpen()')).toBeLessThan(handler.indexOf("case 'ArrowRight'"));
  });
});

function loadUpdaterHelpers() {
  const helperSource = playerSource.match(
    /function _formatBytes\(n\) \{[\s\S]*?\n\}\n\nfunction _updaterReportText\(us, details\) \{[\s\S]*?\n\}/,
  );
  if (!helperSource) throw new Error('Updater helpers not found');

  return new Function(
    `${helperSource[0]}\nreturn { _formatBytes, _formatEta, _updaterEtaSeconds, _formatReleaseDate, _updaterDownloadLine, _updaterCardModel, _updaterReportUrl, _updaterReportText };`,
  )();
}

describe('updater helpers', () => {
  const {
    _formatBytes: formatBytes,
    _formatEta: formatEta,
    _updaterEtaSeconds: etaSeconds,
    _formatReleaseDate: formatReleaseDate,
    _updaterDownloadLine: line,
    _updaterCardModel: cardModel,
    _updaterReportUrl: reportUrl,
    _updaterReportText: reportText,
  } = loadUpdaterHelpers();

  test('download line uses real bytes and ETA when total is known', () => {
    const us = { status: 'downloading', downloaded_bytes: 12 * 1048576, total_bytes: 38 * 1048576, progress_pct: 32 };
    expect(line(us, 20)).toBe('12 MB of 38 MB · 32% · about 20 seconds left');
  });

  test('download line omits percent and ETA when total is unknown', () => {
    const us = { status: 'downloading', downloaded_bytes: 12 * 1048576, total_bytes: null, progress_pct: 0 };
    expect(line(us, null)).toBe('12 MB downloaded');
    expect(line(us, null)).not.toContain('NaN');
  });

  test('eta comes from first and last sample', () => {
    const samples = [{ bytes: 0, t: 0 }, { bytes: 4 * 1048576, t: 2000 }];
    expect(etaSeconds(samples, 38 * 1048576)).toBeCloseTo(17, 5);
    expect(etaSeconds([{ bytes: 0, t: 0 }], 38 * 1048576)).toBe(null);
  });

  test('error card title is the first failing check and report is offered', () => {
    const us = { status: 'error', available_version: '1.9.0', error_message: 'Install failed: No space left on device',
      checks: [{ id: 'location', ok: true, message: 'App is in the Applications folder' },
               { id: 'disk_space', ok: false, message: 'Not enough free space', hint: '120 MB free — the update needs about 160 MB. Free up space, then try again.' }] };
    const model = cardModel(us);
    expect(model.title).toBe('Not enough free space');
    expect(model.canReport).toBe(true);
    expect(model.primaryLabel).toBe('Try Again');
  });

  test('damaged download relabels primary button and unsupported context hides report', () => {
    const damaged = { status: 'error', available_version: '1.9.0', error_message: 'Install failed: signature verification failed',
      checks: [{ id: 'error_clue', ok: false, message: 'The download looked damaged', hint: 'Download it again to get a fresh copy.' }] };
    expect(cardModel(damaged).primaryLabel).toBe('Download again');
    const unsupported = { status: 'unsupported_install_context', checks: [{ id: 'location', ok: false, message: 'Move the app to your Applications folder, then try again.' }] };
    expect(cardModel(unsupported).canReport).toBe(false);
    expect(cardModel(unsupported).title).toBe('Move the app to your Applications folder');
  });

  test('report url encodes fields and keeps under 7000 chars with a huge log tail', () => {
    const us = { status: 'error', current_version: '1.8.2', available_version: '1.9.0', error_message: 'Install failed: boom', checks: [] };
    const details = { platform: 'macOS (arm64)', error: 'Install failed: boom', logs: 'line\n'.repeat(5000) };
    const url = reportUrl(us, details);
    expect(url.length).toBeLessThan(7000);
    expect(url).toContain('app-mode=Installer%2Fupdater');
    expect(url).toContain('install-path=Updated%20from%20an%20older%20version');
    expect(url).toContain('version=1.8.2');
    expect(decodeURIComponent(url)).toContain('&logs=line');
  });

  test('report url carries the redacted error text and check summary', () => {
    const us = { status: 'error', current_version: '1.8.2', available_version: '1.9.0', error_message: 'Install failed: ~/x',
      checks: [{ id: 'location', ok: true, message: 'App is in the Applications folder' },
               { id: 'writable', ok: false, message: "The app folder can't be updated", hint: 'Check its permissions or move the app to Applications.' }] };
    const url = reportUrl(us, { platform: 'macOS (arm64)', error: 'Install failed: ~/x', logs: '' });
    expect(decodeURIComponent(url)).toContain('Checks: location ok; writable failed — The app folder can\'t be updated');
  });

  test('bytes format by unit and round up at unit boundaries', () => {
    expect(formatBytes(0)).toBe('0 MB');
    expect(formatBytes(512)).toBe('1 KB');
    expect(formatBytes(1048575)).toBe('1 MB');
    expect(formatBytes(512 * 1024)).toBe('512 KB');
    expect(formatBytes(12 * 1048576)).toBe('12 MB');
    expect(formatBytes(12.4 * 1048576)).toBe('12.4 MB');
    expect(formatBytes(1.2 * 1073741824)).toBe('1.2 GB');
  });

  test('eta copy handles bad input, seconds and minutes', () => {
    expect(formatEta(null)).toBe(null);
    expect(formatEta(-1)).toBe(null);
    expect(formatEta(0.4)).toBe('less than a second left');
    expect(formatEta(20)).toBe('about 20 seconds left');
    expect(formatEta(125)).toBe('about 2 minutes left');
  });

  test('release date formats the UTC date and passes unknown through', () => {
    expect(formatReleaseDate('2026-12-24T00:30:00Z')).toBe('December 24');
    expect(formatReleaseDate('2026-12-24T23:30:00Z')).toBe('December 24');
    expect(formatReleaseDate('soon')).toBe('soon');
    expect(formatReleaseDate('')).toBe(null);
  });

  test('card copy covers ready, downloading, installing and idle states', () => {
    const ready = cardModel({ status: 'ready_to_install', available_version: '1.9.0', release_date: '2026-12-24T12:00:00Z' });
    expect(ready.kicker).toBe('Update ready');
    expect(ready.title).toBe('Version 1.9.0 is ready');
    expect(ready.meta).toBe('Released December 24');
    expect(ready.canReport).toBe(false);
    expect(cardModel({ status: 'ready_to_install', available_version: '1.9.0' }).meta).toBe(null);
    const downloading = cardModel({ status: 'downloading', available_version: '1.9.0' });
    expect(downloading.kicker).toBe('Updating');
    expect(downloading.title).toBe('Getting version 1.9.0');
    expect(downloading.meta).toBe('You can keep using the app');
    expect(cardModel({ status: 'installing' }).title).toBe('Finishing the update');
    expect(cardModel({ status: 'checking' }).title).toBe('Checking for updates…');
    expect(cardModel({ status: 'up_to_date' }).title).toBe("You're up to date.");
  });

  test('report title, last action and plain text carry the fields', () => {
    const us = { status: 'error', current_version: '1.8.2', available_version: '1.9.0', error_message: 'Install failed: boom', checks: [] };
    const details = { platform: 'macOS (arm64)', error: 'Install failed: boom', logs: 'tail line' };
    const decoded = decodeURIComponent(reportUrl(us, details));
    expect(decoded).toContain('title=Update to 1.9.0 failed on macOS (arm64)');
    expect(decoded).toContain('last-action=Clicked "Restart & Update"');
    expect(decoded).toContain('expected=App restarts on version 1.9.0.');
    const text = reportText(us, details);
    expect(text).toContain('Version: 1.8.2');
    expect(text).toContain('Install failed: boom');
    expect(text).toContain('tail line');
    const check = { status: 'checking', current_version: '1.8.2', available_version: '1.9.0', error_message: 'Download failed: timeout' };
    const checkUrl = decodeURIComponent(reportUrl(check, { platform: 'Linux (x86_64)', error: 'Download failed: timeout', logs: '' }));
    expect(checkUrl).toContain('title=Update to 1.9.0 did not install');
    expect(checkUrl).toContain('last-action=Update checked automatically');
  });
});
