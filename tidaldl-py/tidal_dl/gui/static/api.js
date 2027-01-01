/* music-dl — SPA core: router, state, player, views */
/* Security: All user-supplied data (track names, artist names, etc.) goes
   through textContent or the textEl() helper. innerHTML is ONLY used for
   static SVG icons and structural layout scaffolding — never with user data. */
'use strict';

// ---- UI secret (per-launch; never taken from HTML) ----
let CSRF_TOKEN = '';
let _uiSecretPromise = null;

function _cookieUiSecret() {
  const match = document.cookie.match(/(?:^|; )music_dl_ui=([^;]*)/);
  return match ? decodeURIComponent(match[1]) : '';
}

async function ensureUiSecret() {
  if (CSRF_TOKEN) return CSRF_TOKEN;
  const fromCookie = _cookieUiSecret();
  if (fromCookie) {
    CSRF_TOKEN = fromCookie;
    return CSRF_TOKEN;
  }
  if (_uiSecretPromise) return _uiSecretPromise;
  _uiSecretPromise = (async () => {
    if (typeof _isTauri === 'function' && _isTauri() && window.__TAURI__?.core?.invoke) {
      try {
        const secret = await window.__TAURI__.core.invoke('get_ui_secret');
        if (secret) CSRF_TOKEN = secret;
      } catch (_) { /* browser / missing command */ }
    }
    if (!CSRF_TOKEN) CSRF_TOKEN = _cookieUiSecret();
    return CSRF_TOKEN;
  })();
  try {
    return await _uiSecretPromise;
  } finally {
    _uiSecretPromise = null;
  }
}

async function refreshCsrfToken() {
  CSRF_TOKEN = '';
  return ensureUiSecret();
}

function textEl(tag, text, className) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  return el;
}

function h(tag, attrs, ...children) {
  const e = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'className') e.className = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(e.style, v);
      else if (k.startsWith('on')) e.addEventListener(k.slice(2).toLowerCase(), v);
      else if (typeof v === 'boolean') {
        if (v) e.setAttribute(k, '');
      }
      else e.setAttribute(k, v);
    }
  }
  for (const c of children) {
    if (typeof c === 'string') e.appendChild(document.createTextNode(c));
    else if (c) e.appendChild(c);
  }
  return e;
}

/** Make an element keyboard-activatable (Enter/Space trigger click). */
function a11yClick(el) {
  el.setAttribute('tabindex', '0');
  el.setAttribute('role', 'button');
  el.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      el.click();
    }
  });
}

function formatTime(seconds) {
  if (!seconds || !isFinite(seconds)) return '0:00';
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return m + ':' + String(s).padStart(2, '0');
}

// Semantic quality badges (Lossless / Hi-Res / Lossy)
function _qualityTier(q, fmt, codec) {
  const cl = (codec || '').toLowerCase();
  if (cl === 'aac' || cl === 'mp3' || cl === 'ogg' || cl === 'opus' || cl === 'vorbis')
    return { tier: 'Lossy', cls: 'quality-lossy', desc: (codec || fmt || q) + ' · Lossy', rank: 1 };
  if (cl === 'flac' || cl === 'alac' || cl === 'pcm') {
    const ql = (q || '').toUpperCase();
    if (ql.includes('24BIT') || ql.includes('/24')) {
      const hz = parseInt(ql);
      return { tier: 'Hi-Res', cls: 'quality-hires', desc: q + ' · Hi-Res', rank: hz > 48000 ? 4 : 3 };
    }
    return { tier: 'Lossless', cls: 'quality-lossless', desc: (q || codec) + ' · Lossless', rank: 2 };
  }
  if (!q) return { tier: 'Unknown', cls: 'quality-unknown', desc: 'Unknown quality', rank: 0 };
  const ql = q.toUpperCase();

  if (ql === 'DOLBY_ATMOS' || ql.includes('ATMOS') || ql.includes('DOLBY'))
    return { tier: 'Hi-Res', cls: 'quality-hires', desc: 'Dolby Atmos · Spatial Audio', rank: 5 };
  if (ql === 'HI_RES_LOSSLESS')
    return { tier: 'Hi-Res', cls: 'quality-hires', desc: 'Hi-Res Lossless · 24-bit FLAC', rank: 4 };
  if (ql === 'HI_RES' || ql === 'MQA' || ql.includes('MASTER'))
    return { tier: 'Hi-Res', cls: 'quality-hires', desc: 'Hi-Res · MQA', rank: 3 };
  if (ql === 'LOSSLESS')
    return { tier: 'Lossless', cls: 'quality-lossless', desc: 'Lossless · CD 16-bit', rank: 2 };
  if (ql === 'HIGH')
    return { tier: 'Lossy', cls: 'quality-lossy', desc: 'HIGH · 320 kbps', rank: 1 };
  if (ql === 'LOW')
    return { tier: 'Lossy', cls: 'quality-lossy', desc: 'LOW · 96 kbps', rank: 0 };

  if (ql === 'FLAC' || ql === 'WAV')
    return { tier: 'Lossless', cls: 'quality-lossless', desc: q + ' · Lossless', rank: 2 };
  if (ql === 'MP3' || ql === 'AAC' || ql === 'OGG')
    return { tier: 'Lossy', cls: 'quality-lossy', desc: q + ' · Lossy', rank: 1 };
  if ((fmt || '').toLowerCase() === 'm4a')
    return { tier: 'Unknown', cls: 'quality-unknown', desc: 'M4A · Unknown', rank: 0 };

  return { tier: 'Unknown', cls: 'quality-unknown', desc: q || fmt || 'Unknown quality', rank: 0 };
}

function qualityClass(q, fmt, codec) { return _qualityTier(q, fmt, codec).cls; }
function qualityLabel(q, fmt, codec) { return _qualityTier(q, fmt, codec).tier; }
function qualityTitle(q, fmt, codec) { return _qualityTier(q, fmt, codec).desc; }
function qualityRank(q, fmt, codec) { return _qualityTier(q, fmt, codec).rank; }

function artGradient(id) {
  const hue = ((id || 0) * 137.508) % 360;
  const h2 = (hue + 40) % 360;
  return 'linear-gradient(145deg, hsl(' + hue + ', 35%, 18%), hsl(' + h2 + ', 40%, 28%), hsl(' + hue + ', 30%, 12%))';
}

/**
 * Call onMissing (with img as `this`, and reason 'error' or 'noart') when an
 * artwork <img> errors or loads the server's 1x1 transparent "no art" PNG.
 * Deferred to a microtask so callers can append img before replaceWith/remove.
 */
function bindArtFallback(img, onMissing) {
  let failed = false;
  const fail = (reason) => {
    if (failed) return;
    failed = true;
    queueMicrotask(() => onMissing.call(img, img, reason));
  };
  img.addEventListener('error', () => fail('error'));
  img.addEventListener('load', () => {
    if (img.naturalWidth <= 1) fail('noart');
  });
  if (img.complete) {
    if (img.naturalWidth <= 1) fail('noart');
    else failed = true;
  }
}

/** Create an SVG element from a static icon template (no user data). */
function svgIcon(pathsMarkup) {
  const wrapper = document.createElement('span');
  // SAFE: pathsMarkup is always a hardcoded string constant from ICONS below.
  // It never contains user-supplied data.
  wrapper.innerHTML = pathsMarkup; // eslint-disable-line -- static SVG only
  return wrapper.firstElementChild;
}

// ---- SVG ICON TEMPLATES (static, no user data) ----
const ICONS = {
  download: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
  check: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="20 6 9 17 4 12"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>',
  music: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>',
  chevronLeft: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="15 18 9 12 15 6"/></svg>',
  chevronRight: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="9 18 15 12 9 6"/></svg>',
  play: '<polygon points="5 3 19 12 5 21 5 3"/>',
  pause: '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>',
  back: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="15 18 9 12 15 6"/></svg>',
  close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  more: '<svg viewBox="0 0 24 24" fill="currentColor" stroke="none"><circle cx="5" cy="12" r="1.75"/><circle cx="12" cy="12" r="1.75"/><circle cx="19" cy="12" r="1.75"/></svg>',
  arrowUp: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>',
  layers: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
  refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>',
  externalLink: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
  chevronUp: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="18 15 12 9 6 15"/></svg>',
  chevronDown: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="6 9 12 15 18 9"/></svg>',
  playNext: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><polyline points="17 11 12 6 7 11"/><line x1="12" y1="6" x2="12" y2="18"/><line x1="5" y1="4" x2="19" y2="4"/></svg>',
  folder: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>',
};

const state = {
  view: 'home',
  searchQuery: '',
  searchType: 'tracks',
  searchResults: null,
  albumQualityFilter: 'all',
  albumRatingFilter: 'all',
  queue: [],
  queueOriginal: [],
  queueIndex: -1,
  queueSource: 'other',
  playing: false,
  shuffle: false,
  repeat: 'off',  // 'off' | 'all' | 'one'
  volume: 0.7,
  smartShuffle: false,
  settingsReadOnly: false,
  settingsAccess: null,
};
let _settingsLoad = null;
let _queueEntrySeq = 0;

async function _ensureSettingsLoaded() {
  if (state.settings) return state.settings;
  if (!_settingsLoad) {
    _settingsLoad = api('/settings')
      .then(settings => {
        state.settings = settings;
        return settings;
      })
      .catch(err => {
        _settingsLoad = null;
        throw err;
      });
  }
  return _settingsLoad;
}

// Keyed by path for local tracks or "tidal:{id}" for Tidal tracks
const _favCache = {};

async function loadFavCache(tracks) {
  const paths = [];
  const tids = [];
  tracks.forEach(t => {
    if (t.path) paths.push(t.path);
    else if (t.id) tids.push(t.id);
  });
  if (!paths.length && !tids.length) return;

  try {
    const params = new URLSearchParams();
    if (paths.length) params.set('paths', paths.join(','));
    if (tids.length) params.set('tidal_ids', tids.join(','));
    const data = await api('/library/favorites/check?' + params.toString());
    Object.assign(_favCache, data.favorites || {});
  } catch (_) {}
}

async function toggleFavorite(track, btn) {
  const body = {
    path: track.path || null,
    tidal_id: track.id || null,
    artist: track.artist || null,
    title: track.name || null,
    album: track.album || null,
    isrc: track.isrc || null,
    cover_url: track.cover_url || null,
  };

  // Optimistic toggle — update UI immediately, revert on failure
  const key = track.path || (track.id ? 'tidal:' + track.id : null);
  const wasFav = key ? !!_favCache[key] : btn.classList.contains('hearted');
  btn.classList.toggle('hearted', !wasFav);
  btn.setAttribute('aria-pressed', !wasFav ? 'true' : 'false');
  if (key) _favCache[key] = !wasFav;
  updatePlayerHeart();

  try {
    const res = await api('/library/favorites/toggle', {
      method: 'POST',
      body,
    });

    // Sync with server truth in case of race
    if (key) _favCache[key] = res.favorited;
    btn.classList.toggle('hearted', res.favorited);
    btn.setAttribute('aria-pressed', res.favorited ? 'true' : 'false');
    updatePlayerHeart();
  } catch (err) {
    // Revert optimistic update
    btn.classList.toggle('hearted', wasFav);
    btn.setAttribute('aria-pressed', wasFav ? 'true' : 'false');
    if (key) _favCache[key] = wasFav;
    updatePlayerHeart();
    toast('Failed to update favorite', 'error');
  }
}

async function upgradeTrack(track) {
  const localPath = track.local_path || track.path;
  if (!localPath) { toast('No local file path', 'error'); return; }
  const isrc = track.isrc;
  if (!isrc) { toast('No ISRC — cannot match on Tidal', 'error'); return; }

  toast('Checking Tidal for upgrade...', 'success');

  try {
    const probeData = await api('/upgrade/probe', { method: 'POST', body: { isrcs: [isrc] } });
    const result = (probeData.results || [])[0];
    if (!result || !result.upgradeable) {
      toast('Already at best available quality', 'success');
      return;
    }
    toast('Upgrading to ' + qualityLabel(result.max_quality) + '...', 'success', 5000);
    await api('/upgrade/start', { method: 'POST', body: { track_paths: [localPath] } });
  } catch (err) {
    toast('Upgrade failed: ' + (err.message || err), 'error');
  }
}

function _playlistUpgradeTargetRank() {
  return { 'HI_RES': 3, 'HI_RES_LOSSLESS': 4 }[state.settings?.upgrade_target_quality] || 4;
}

function _playlistUpgradeCandidates(tracks) {
  const targetRank = _playlistUpgradeTargetRank();
  return (tracks || []).filter(t => {
    if (!t || !t.is_local || !t.isrc) return false;
    return qualityRank(t.quality, t.format, t.codec) < targetRank;
  });
}

function _setPlaylistUpgradeBadge(trackList, track, maxQuality) {
  // Escape the key: quotes/backslashes in a track key would break (or
  // silently widen) the attribute selector.
  const row = trackList.querySelector('[data-track-id="' + CSS.escape(_trackKey(track)) + '"]');
  if (!row) return false;
  const ex = row.querySelector('.upgrade-badge');
  if (ex) ex.remove();

  const probeRanks = { 'LOW': 0, 'HIGH': 1, 'LOSSLESS': 2, 'HI_RES': 3, 'HI_RES_LOSSLESS': 4 };
  const localRank = qualityRank(track.quality, track.format, track.codec);
  const probeRank = probeRanks[maxQuality] || 0;
  const targetRank = _playlistUpgradeTargetRank();
  if (probeRank <= localRank || probeRank < targetRank) return false;

  const badge = h('span', { className: 'upgrade-badge' });
  badge.appendChild(svgIcon(ICONS.arrowUp));
  badge.appendChild(document.createTextNode(qualityLabel(maxQuality)));
  const metaCell = row.querySelector('.track-artist');
  if (metaCell && metaCell.parentElement) metaCell.parentElement.appendChild(badge);
  return true;
}

async function _scanPlaylistUpgrades(tracks, trackList, upgradeBtn, refreshBtn, options) {
  const opts = options || {};
  const force = !!opts.force;

  try {
    await _ensureSettingsLoaded();
  } catch (_) {
    upgradeBtn.style.display = 'none';
    if (refreshBtn) refreshBtn.style.display = 'none';
    return;
  }

  const candidates = _playlistUpgradeCandidates(tracks);
  if (candidates.length === 0) {
    upgradeBtn.style.display = 'none';
    if (refreshBtn) refreshBtn.style.display = 'none';
    return;
  }

  const byIsrc = new Map();
  candidates.forEach(track => {
    const list = byIsrc.get(track.isrc) || [];
    list.push(track);
    byIsrc.set(track.isrc, list);
  });

  const applyResults = (results, upgradeableMap, unresolved, resolveMisses) => {
    (results || []).forEach(result => {
      const isrc = result.isrc;
      const matches = byIsrc.get(isrc) || [];
      if (resolveMisses || (result.tidal_track_id && result.max_quality)) {
        unresolved.delete(isrc);
      }
      matches.forEach(track => {
        if (!result.tidal_track_id || !result.max_quality) return;
        if (!_setPlaylistUpgradeBadge(trackList, track, result.max_quality)) return;
        const key = (track.local_path || track.path || '') + '::' + result.tidal_track_id;
        upgradeableMap.set(key, { path: track.local_path || track.path, tidal_track_id: result.tidal_track_id });
      });
    });
  };

  const unresolved = new Set([...byIsrc.keys()]);
  const upgradeableMap = new Map();
  const isrcs = [...byIsrc.keys()];

  if (force) {
    trackList.querySelectorAll('.upgrade-badge').forEach(badge => badge.remove());
  }

  upgradeBtn.style.display = '';
  upgradeBtn.disabled = true;
  upgradeBtn.textContent = 'Checking upgrades...';
  upgradeBtn.title = 'Checking Tidal for higher quality versions';
  if (refreshBtn) {
    refreshBtn.style.display = '';
    refreshBtn.disabled = true;
    refreshBtn.title = 'Refresh upgrade availability';
  }

  try {
    if (!force) {
      for (let i = 0; i < isrcs.length; i += 100) {
        const batch = isrcs.slice(i, i + 100);
        const statusData = await api('/upgrade/status?isrcs=' + encodeURIComponent(batch.join(',')));
        applyResults(statusData.results, upgradeableMap, unresolved, false);
      }
    }

    const misses = force ? isrcs : [...unresolved];
    for (let i = 0; i < misses.length; i += 50) {
      const batch = misses.slice(i, i + 50);
      const probeData = await api('/upgrade/probe', { method: 'POST', body: { isrcs: batch, force: force } });
      applyResults(probeData.results, upgradeableMap, unresolved, true);
    }
  } catch (_) {
    upgradeBtn.style.display = 'none';
    if (refreshBtn) refreshBtn.style.display = 'none';
    return;
  }

  if (refreshBtn) {
    refreshBtn.disabled = false;
    refreshBtn.onclick = () => { _scanPlaylistUpgrades(tracks, trackList, upgradeBtn, refreshBtn, { force: true }); };
  }

  const allUpgradeable = [...upgradeableMap.values()].filter(item => item.path && item.tidal_track_id);
  if (allUpgradeable.length === 0) {
    upgradeBtn.textContent = 'No Upgrades Available';
    upgradeBtn.disabled = true;
    upgradeBtn.title = 'No higher quality playlist tracks found';
    return;
  }

  upgradeBtn.textContent = 'Upgrade ' + allUpgradeable.length + ' Tracks';
  upgradeBtn.disabled = false;
  upgradeBtn.title = 'Upgrade playlist tracks with higher quality available on Tidal';
  upgradeBtn.onclick = async () => {
    upgradeBtn.disabled = true;
    upgradeBtn.textContent = 'Upgrading...';
    try {
      const resp = await api('/upgrade/start', {
        method: 'POST',
        body: { tracks: allUpgradeable.map(u => ({ path: u.path, tidal_track_id: u.tidal_track_id })) }
      });
      if (resp.count > 0) { refreshDlBadge(); _ensureGlobalSSE(); }
      // `resp.count || allUpgradeable.length` would toast success even when
      // the server queued zero tracks — only fall back when count is absent.
      const started = typeof resp.count === 'number' ? resp.count : allUpgradeable.length;
      if (started > 0) {
        toast('Upgrade started for ' + started + ' tracks', 'success');
      } else {
        toast('No tracks were queued for upgrade', 'error');
      }
    } catch (err) {
      toast('Upgrade failed', 'error');
      upgradeBtn.disabled = false;
      upgradeBtn.textContent = 'Upgrade ' + allUpgradeable.length + ' Tracks';
    }
  };
}

const _origFetch = window.fetch;
window.fetch = async (...args) => {
  const resp = await _origFetch(...args);
  if (resp.status === 409) {
    const raw = args[0];
    const url = typeof raw === 'string' ? raw : (raw && raw.url) || '';
    if (!String(url).includes('/api/playback/local')) {
      const data = await resp.clone().json().catch(() => null);
      toast(data?.detail || 'Operation in progress \u2014 try again shortly.', 'error');
    }
  }
  return resp;
};

const apiCache = {};

async function api(path, options) {
  const opts = options || {};
  const method = opts.method || 'GET';
  const headers = {};
  const secret = await ensureUiSecret();
  if (secret) {
    headers['X-Music-DL-UI'] = secret;
    headers['X-CSRF-Token'] = secret;
  }

  if (method !== 'GET') {
    headers['Content-Type'] = 'application/json';
  }

  const controller = opts.timeoutMs ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), opts.timeoutMs) : null;
  let resp;
  try {
    resp = await fetch('/api' + path, {
      method,
      headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: controller ? controller.signal : undefined,
    });
  } finally {
    if (timer) clearTimeout(timer);
  }

  if (!resp.ok) {
    const detail = await resp.json().catch(() => ({}));
    const payload = detail.detail;
    if (
      resp.status === 403 &&
      (payload === 'Forbidden: invalid or missing CSRF token' ||
        payload === 'Forbidden: invalid or missing UI secret') &&
      !opts._csrfRetried
    ) {
      await refreshCsrfToken();
      return api(path, { ...opts, _csrfRetried: true });
    }
    const message = typeof payload === 'string'
      ? payload
      : (payload && payload.message) || 'API error ' + resp.status;
    const error = new Error(message);
    error.status = resp.status;
    error.detail = payload || message;
    throw error;
  }

  return resp.json();
}

function _isTidalAuthError(error) {
  return !!(
    error &&
    error.status === 401 &&
    typeof error.detail === 'string' &&
    error.detail.toLowerCase().includes('not logged in to tidal')
  );
}

async function apiTidal(path, options) {
  try {
    return await api(path, options);
  } catch (error) {
    const detail = error && error.detail;
    const needsAttention = !!(
      error &&
      error.status === 401 &&
      (
        (detail && typeof detail === 'object' && detail.auth_state === 'needs_attention') ||
        (typeof detail === 'string' && detail.toLowerCase().includes('needs attention')) ||
        (error.message && String(error.message).toLowerCase().includes('needs attention'))
      )
    );
    if (needsAttention) {
      toast('Session needs attention. Use Connect to sign in.', 'error');
      if (typeof _refreshTidalStatus === 'function') _refreshTidalStatus();
    }
    throw error;
  }
}

let toastContainer;

function toast(message, type, durationMs) {
  if (!toastContainer) {
    toastContainer = h('div', { className: 'toast-container', role: 'status', 'aria-live': 'polite' });
    document.body.appendChild(toastContainer);
  }
  const t = textEl('div', message, 'toast' + (type ? ' ' + type : ''));
  toastContainer.appendChild(t);
  setTimeout(() => { t.remove(); }, durationMs || (type === 'error' ? 5000 : 3000));
}

function toastSticky(contentEl) {
  if (!toastContainer) {
    toastContainer = h('div', { className: 'toast-container', role: 'status', 'aria-live': 'polite' });
    document.body.appendChild(toastContainer);
  }
  toastContainer.appendChild(contentEl);
  return contentEl;
}

function inlineConfirm(message, onYes) {
  const prevFocus = document.activeElement;
  const closeOverlay = () => {
    overlay.remove();
    if (prevFocus && typeof prevFocus.focus === 'function' && document.contains(prevFocus)) {
      prevFocus.focus();
    }
  };
  const overlay = h('div', { className: 'confirm-overlay', role: 'dialog', 'aria-modal': 'true' });
  const card = h('div', { className: 'confirm-card' });
  card.appendChild(textEl('p', message, 'confirm-msg'));
  const actions = h('div', { className: 'confirm-actions' });
  const cancelBtn = textEl('button', 'Cancel', 'confirm-btn confirm-cancel');
  const okBtn = textEl('button', 'Continue', 'confirm-btn confirm-ok');
  cancelBtn.addEventListener('click', closeOverlay);
  okBtn.addEventListener('click', () => { closeOverlay(); onYes(); });
  actions.appendChild(cancelBtn);
  actions.appendChild(okBtn);
  card.appendChild(actions);
  overlay.appendChild(card);
  document.body.appendChild(overlay);
  overlay.addEventListener('click', (e) => { if (e.target === overlay) closeOverlay(); });

  // Focus trap
  const focusable = [cancelBtn, okBtn];
  cancelBtn.focus();
  overlay.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); closeOverlay(); return; }
    if (e.key !== 'Tab') return;
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first) { e.preventDefault(); last.focus(); }
    } else {
      if (document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  });
}

const _ctxIcons = {
  folder: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2 4.5V12a1 1 0 001 1h10a1 1 0 001-1V6a1 1 0 00-1-1H8L6.5 3H3a1 1 0 00-1 1v.5z"/></svg>',
  download: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M14 10.5V13a1 1 0 01-1 1H3a1 1 0 01-1-1v-2.5"/><polyline points="5 7.5 8 10.5 11 7.5"/><line x1="8" y1="10.5" x2="8" y2="2"/></svg>',
  play: '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor"><polygon points="5 3 12 8 5 13 5 3"/></svg>',
  music: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 12V3l7-1v8"/><circle cx="4" cy="12" r="2"/><circle cx="11" cy="10" r="2"/></svg>',
  trash: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4.5h10M6.5 7v4M9.5 7v4M4 4.5l.5 8a1 1 0 001 1h5a1 1 0 001-1l.5-8M6 4.5V3a1 1 0 011-1h2a1 1 0 011 1v1.5"/></svg>',
  disc: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="6"/><circle cx="8" cy="8" r="1.5"/></svg>',
  heart: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M13.6 3.5a3.5 3.5 0 00-5 0L8 4.1l-.6-.6a3.5 3.5 0 00-5 5l.6.6L8 14l5-4.9.6-.6a3.5 3.5 0 000-5z"/></svg>',
  user: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="5.5" r="2.5"/><path d="M3 13.5c0-2.5 2.2-4 5-4s5 1.5 5 4"/></svg>',
  arrowUp: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="13" x2="8" y2="3"/><polyline points="4 7 8 3 12 7"/></svg>',
};

function _createSvgIcon(key) {
  const t = document.createElement('template');
  t.innerHTML = _ctxIcons[key];  // safe: hardcoded SVG literals only
  return t.content.firstChild;
}

function showContextMenu(e, items, triggerEl) {
  const old = document.querySelector('.ctx-menu');
  if (old) old.remove();

  const returnTarget = triggerEl || document.activeElement;
  const menu = h('div', { className: 'ctx-menu', role: 'menu' });
  const menuButtons = [];

  items.forEach(item => {
    if (item === 'sep') {
      menu.appendChild(h('div', { className: 'ctx-menu-sep', role: 'separator' }));
      return;
    }
    if (item && item.type === 'header') {
      const hdr = h('div', { className: 'ctx-menu-header' });
      hdr.appendChild(textEl('div', item.title || '', 'ctx-menu-title'));
      if (item.subtitle) hdr.appendChild(textEl('div', item.subtitle, 'ctx-menu-subtitle'));
      menu.appendChild(hdr);
      return;
    }
    if (item && item.type === 'section') {
      menu.appendChild(textEl('div', item.label || '', 'ctx-menu-section'));
      return;
    }
    const btn = h('button', {
      type: 'button',
      role: 'menuitem',
      className: 'ctx-menu-item' + (item.className ? ' ' + item.className : ''),
    });
    if (item.icon) btn.appendChild(_createSvgIcon(item.icon));
    btn.appendChild(document.createTextNode(item.label));
    btn.addEventListener('click', () => { closeMenu(false); item.action(); });
    menu.appendChild(btn);
    menuButtons.push(btn);
  });

  document.body.appendChild(menu);

  const rect = menu.getBoundingClientRect();
  let x = e.clientX, y = e.clientY;
  if (x + rect.width > window.innerWidth) x = window.innerWidth - rect.width - 4;
  if (y + rect.height > window.innerHeight) y = window.innerHeight - rect.height - 4;
  if (x < 0) x = 4;
  if (y < 0) y = 4;
  menu.style.left = x + 'px';
  menu.style.top = y + 'px';

  function closeMenu(restoreFocus) {
    menu.remove();
    cleanup();
    if (restoreFocus && returnTarget && typeof returnTarget.focus === 'function' && document.contains(returnTarget)) {
      returnTarget.focus();
    }
  }
  function dismiss(ev) {
    if (!menu.contains(ev.target)) closeMenu(false);
  }
  function onKey(ev) {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      closeMenu(true);
      return;
    }
    if (!menuButtons.length) return;
    const idx = menuButtons.indexOf(document.activeElement);
    if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      menuButtons[(idx + 1) % menuButtons.length].focus();
    } else if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      menuButtons[(idx - 1 + menuButtons.length) % menuButtons.length].focus();
    } else if (ev.key === 'Home') {
      ev.preventDefault();
      menuButtons[0].focus();
    } else if (ev.key === 'End') {
      ev.preventDefault();
      menuButtons[menuButtons.length - 1].focus();
    }
  }
  function cleanup() {
    document.removeEventListener('mousedown', dismiss, true);
    document.removeEventListener('keydown', onKey, true);
  }
  setTimeout(() => {
    document.addEventListener('mousedown', dismiss, true);
    document.addEventListener('keydown', onKey, true);
  }, 0);
  if (triggerEl && menuButtons.length) menuButtons[0].focus();
}

let _shortcutPlatformCache = null;

function _resetShortcutPlatformCache() {
  _shortcutPlatformCache = null;
}

function _currentUiPlatform() {
  return _shortcutPlatformCache || _navigatorShortcutPlatform();
}

function _revealActionLabel(platform) {
  const p = platform || _currentUiPlatform();
  if (p === 'mac') return 'Reveal in Finder';
  if (p === 'win') return 'Show in Explorer';
  return 'Show in Files';
}

function _revealedToastText(platform) {
  const p = platform || _currentUiPlatform();
  if (p === 'mac') return 'Revealed in Finder';
  if (p === 'win') return 'Shown in Explorer';
  return 'Opened containing folder';
}

function _normalizeShortcutPlatform(value) {
  const raw = String(value || '').toLowerCase();
  if (raw.includes('mac') || raw.includes('darwin') || raw.includes('iphone') || raw.includes('ipad')) {
    return 'mac';
  }
  if (raw.includes('win')) return 'win';
  return 'linux';
}

function _navigatorShortcutPlatform(nav) {
  const source = nav || (typeof navigator !== 'undefined' ? navigator : {});
  const raw = String(
    (source.userAgentData && source.userAgentData.platform)
    || source.platform
    || source.userAgent
    || ''
  );
  return _normalizeShortcutPlatform(raw);
}

async function _resolveShortcutPlatform(opts) {
  const options = opts || {};
  if (!options.fresh && _shortcutPlatformCache) return _shortcutPlatformCache;
  const tauri = options.tauri !== undefined
    ? options.tauri
    : (typeof window !== 'undefined' ? window.__TAURI__ : undefined);
  const nav = options.navigator !== undefined
    ? options.navigator
    : (typeof navigator !== 'undefined' ? navigator : undefined);
  try {
    if (tauri && tauri.os && typeof tauri.os.platform === 'function') {
      _shortcutPlatformCache = _normalizeShortcutPlatform(await tauri.os.platform());
      return _shortcutPlatformCache;
    }
    if (tauri && tauri.core && typeof tauri.core.invoke === 'function') {
      _shortcutPlatformCache = _normalizeShortcutPlatform(await tauri.core.invoke('plugin:os|platform'));
      return _shortcutPlatformCache;
    }
  } catch (_) { /* fall through to navigator */ }
  _shortcutPlatformCache = _navigatorShortcutPlatform(nav);
  return _shortcutPlatformCache;
}

function _shortcutKeycaps(keys, platform) {
  const isMac = platform === 'mac';
  const symbol = (glyph, ariaLabel) => ({ glyph, ariaLabel, symbol: true });
  const letter = (glyph, ariaLabel) => ({ glyph, ariaLabel, symbol: false });
  return keys.map((key) => {
    switch (key) {
      case 'Mod':
        return isMac ? symbol('\u2318', 'Command') : letter('Ctrl', 'Control');
      case 'Shift':
        return isMac ? symbol('\u21E7', 'Shift') : letter('Shift', 'Shift');
      case 'Alt':
      case 'Option':
        return isMac ? symbol('\u2325', 'Option') : letter('Alt', 'Alt');
      case 'Ctrl':
        return isMac ? symbol('\u2303', 'Control') : letter('Ctrl', 'Control');
      case 'ArrowLeft':
        return symbol('\u2190', 'Left arrow');
      case 'ArrowRight':
        return symbol('\u2192', 'Right arrow');
      case 'ArrowUp':
        return symbol('\u2191', 'Up arrow');
      case 'ArrowDown':
        return symbol('\u2193', 'Down arrow');
      case 'Space':
        return letter('Space', 'Space');
      default:
        return letter(key, key);
    }
  });
}

function _playbackShortcutRows() {
  return [
    { keys: ['Space'], label: 'Play / Pause' },
    { keys: ['ArrowLeft'], label: 'Back 10s' },
    { keys: ['ArrowRight'], label: 'Forward 10s' },
    { keys: ['Mod', 'K'], label: 'Search' },
    { keys: ['Mod', 'L'], label: 'Lyrics' },
    { keys: ['Mod', 'Shift', 'Q'], label: 'Queue' },
  ];
}

function _renderShortcutKeycaps(keys, platform) {
  const wrap = h('span', { className: 'shortcut-keys' });
  _shortcutKeycaps(keys, platform).forEach((cap) => {
    wrap.appendChild(h('kbd', {
      className: cap.symbol ? 'shortcut-keycap shortcut-keycap-symbol' : 'shortcut-keycap',
      'aria-label': cap.ariaLabel,
    }, cap.glyph));
  });
  return wrap;
}

function _renderShortcutStrip(platform) {
  const shortcuts = h('div', { className: 'settings-shortcuts' });
  _playbackShortcutRows().forEach((row) => {
    shortcuts.appendChild(h('div', { className: 'settings-shortcut-row' },
      textEl('span', row.label, 'settings-shortcut-label'),
      _renderShortcutKeycaps(row.keys, platform)
    ));
  });
  return shortcuts;
}

// ---- SHORTCUTS HELP OVERLAY ----
async function toggleShortcutsHelp() {
  const existing = document.querySelector('.shortcuts-overlay');
  if (existing) {
    const returnEl = existing._prevFocus;
    existing.remove();
    if (returnEl && typeof returnEl.focus === 'function' && document.contains(returnEl)) returnEl.focus();
    return;
  }

  const prevFocus = document.activeElement;
  const platform = await _resolveShortcutPlatform();
  if (document.querySelector('.shortcuts-overlay')) return;

  const groups = [
    { label: 'Playback', rows: [
      { keys: ['Space'], action: 'Play / Pause' },
      { keys: ['K'], action: 'Play / Pause' },
      { keys: ['M'], action: 'Mute / Unmute' },
      { keys: ['Shift', 'N'], action: 'Next track' },
      { keys: ['Shift', 'P'], action: 'Previous track' },
    ]},
    { label: 'Seeking', rows: [
      { keys: ['J'], action: 'Back 10s' },
      { keys: ['L'], action: 'Forward 10s' },
      { keys: ['ArrowLeft'], action: 'Back 10s' },
      { keys: ['ArrowRight'], action: 'Forward 10s' },
      { keys: ['0'], action: 'Restart track' },
      { keys: ['Home'], action: 'Restart track' },
      { keys: ['End'], action: 'Jump to end' },
      { keys: ['1\u20139'], action: 'Jump to 10\u201390%' },
    ]},
    { label: 'Volume', rows: [
      { keys: ['ArrowUp'], action: 'Volume up' },
      { keys: ['ArrowDown'], action: 'Volume down' },
    ]},
    { label: 'Navigation', rows: [
      { keys: ['/'], action: 'Focus search' },
      { keys: ['Mod', 'K'], action: 'Focus search' },
      { keys: ['Mod', 'L'], action: 'Toggle lyrics' },
      { keys: ['Mod', 'Shift', 'Q'], action: 'Toggle queue' },
      { keys: ['?'], action: 'This help' },
    ]},
  ];

  const overlay = h('div', {
    className: 'shortcuts-overlay',
    role: 'dialog',
    'aria-modal': 'true',
    'aria-labelledby': 'shortcuts-modal-title',
  });
  overlay._prevFocus = prevFocus;
  const closeModal = () => {
    overlay.remove();
    if (prevFocus && typeof prevFocus.focus === 'function' && document.contains(prevFocus)) {
      prevFocus.focus();
    }
  };
  const card = h('div', { className: 'shortcuts-card' });
  const header = h('div', { className: 'shortcuts-header' });
  header.appendChild(h('h2', { id: 'shortcuts-modal-title', className: 'shortcuts-title' }, 'Keyboard Shortcuts'));
  const closeBtn = h('button', { type: 'button', className: 'shortcuts-close', 'aria-label': 'Close shortcuts help' }, svgIcon(ICONS.close));
  closeBtn.addEventListener('click', closeModal);
  header.appendChild(closeBtn);
  card.appendChild(header);

  const colsWrap = h('div', { className: 'shortcuts-columns' });
  const leftCol = h('div', { className: 'shortcuts-col' });
  const rightCol = h('div', { className: 'shortcuts-col' });
  groups.forEach((group, idx) => {
    const targetCol = (idx === 0 || idx === 3) ? leftCol : rightCol;
    targetCol.appendChild(textEl('h3', group.label, 'shortcuts-group'));
    const grid = h('div', { className: 'shortcuts-grid' });
    for (const row of group.rows) {
      grid.appendChild(_renderShortcutKeycaps(row.keys, platform));
      grid.appendChild(textEl('span', row.action, 'shortcut-action'));
    }
    targetCol.appendChild(grid);
  });
  colsWrap.appendChild(leftCol);
  colsWrap.appendChild(rightCol);
  card.appendChild(colsWrap);

  const footer = h('div', { className: 'shortcuts-footer' });
  footer.appendChild(textEl('span', 'Platform-aware shortcuts'));
  footer.appendChild(textEl('span', 'Esc to close'));
  card.appendChild(footer);

  overlay.appendChild(card);
  document.body.appendChild(overlay);

  overlay.addEventListener('click', (e) => { if (e.target === overlay) closeModal(); });
  overlay.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.preventDefault(); closeModal(); } });
  closeBtn.focus();
}
