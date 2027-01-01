const { describe, expect, test } = require('bun:test');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');

const apiSource = readFileSync(
  join(import.meta.dir, '../tidal_dl/gui/static/api.js'),
  'utf8',
);
const playerSource = readFileSync(
  join(import.meta.dir, '../tidal_dl/gui/static/player.js'),
  'utf8',
);
const viewsSource = readFileSync(
  join(import.meta.dir, '../tidal_dl/gui/static/views.js'),
  'utf8',
);

function loadQueueHelpers() {
  const start = playerSource.indexOf('function _moveQueueItem(');
  const end = playerSource.indexOf('function toggleQueue(');
  if (start < 0 || end <= start) throw new Error('queue helpers not found');
  return new Function(
    `${playerSource.slice(start, end)}\nreturn { _moveQueueItem, _clearUpNext, _shuffleUpNext, _formatQueueMeta };`,
  )();
}

function loadRevealHelpers() {
  const start = apiSource.indexOf('let _shortcutPlatformCache = null;');
  const end = apiSource.indexOf('function _normalizeShortcutPlatform(');
  if (start < 0 || end <= start) throw new Error('reveal helpers not found');
  return new Function(
    `${apiSource.slice(start, end)}\nreturn { _revealActionLabel, _revealedToastText };`,
  )();
}

function loadListeningInsight() {
  const start = viewsSource.indexOf('function _insight(');
  const end = viewsSource.indexOf('function _tracksInsight(');
  if (start < 0 || end <= start) throw new Error('_listeningInsight not found');

  function createNode(tag) {
    return {
      tag,
      className: '',
      children: [],
      appendChild(child) {
        this.children.push(typeof child === 'string' ? { textContent: child } : child);
        return child;
      },
      get textContent() {
        return this.children.map(c => c.textContent || '').join('');
      },
    };
  }
  const h = (tag, props = {}, ...children) => {
    const node = createNode(tag);
    if (props && props.className) node.className = props.className;
    children.forEach(c => { if (c) node.appendChild(c); });
    return node;
  };
  const doc = { createTextNode: (t) => ({ textContent: String(t) }) };
  return new Function(
    'h',
    'document',
    `${viewsSource.slice(start, end)}\nreturn _listeningInsight;`,
  )(h, doc);
}

describe('queue panel helpers', () => {
  test('_moveQueueItem reorders tracks and updates queueIndex across active boundary', () => {
    const { _moveQueueItem } = loadQueueHelpers();
    const a = { id: 1 }, b = { id: 2 }, c = { id: 3 }, d = { id: 4 };

    // Move item after active (index 3) before active (index 0) -> active shifts 1 -> 2
    const r1 = _moveQueueItem([a, b, c, d], [a, b, c, d], 1, 3, 0, false);
    expect(r1.queue).toEqual([d, a, b, c]);
    expect(r1.queueOriginal).toEqual([d, a, b, c]);
    expect(r1.queueIndex).toBe(2);

    // Move item before active (index 0) after active (index 3) -> active shifts 2 -> 1
    const r2 = _moveQueueItem(r1.queue, r1.queueOriginal, r1.queueIndex, 0, 3, true);
    expect(r2.queue).toEqual([a, b, c, d]);
    expect(r2.queueOriginal).toEqual([d, a, b, c]); // preserved when shuffle is true
    expect(r2.queueIndex).toBe(1);
  });

  test('_moveQueueItem ignores out-of-bounds or no-op moves', () => {
    const { _moveQueueItem } = loadQueueHelpers();
    const q = [{ id: 1 }, { id: 2 }];
    expect(_moveQueueItem(q, q, 0, -1, 1, false).queue).toEqual(q);
    expect(_moveQueueItem(q, q, 0, 1, 1, false).queueIndex).toBe(0);
  });

  test('_clearUpNext keeps only active track when playing and empties when idle', () => {
    const { _clearUpNext } = loadQueueHelpers();
    const a = { id: 1 }, b = { id: 2 }, c = { id: 3 };

    const playingCleared = _clearUpNext([a, b, c], [c, b, a], 1);
    expect(playingCleared).toEqual({ queue: [b], queueOriginal: [b], queueIndex: 0 });

    const idleCleared = _clearUpNext([a, b], [a, b], -1);
    expect(idleCleared).toEqual({ queue: [], queueOriginal: [], queueIndex: -1 });
  });

  test('_shuffleUpNext keeps played and active tracks intact and shuffles only upcoming tracks', () => {
    const { _shuffleUpNext } = loadQueueHelpers();
    const played = { id: 'p' };
    const active = { id: 'a' };
    const up = [{ id: 1 }, { id: 2 }, { id: 3 }, { id: 4 }];
    const queue = [played, active, ...up];

    const shuffled = _shuffleUpNext(queue, 1);
    expect(shuffled.slice(0, 2)).toEqual([played, active]);
    expect(shuffled.slice(2).map(t => t.id).sort((x, y) => x - y)).toEqual([1, 2, 3, 4]);

    const idle = _shuffleUpNext(up, -1);
    expect(idle.map(t => t.id).sort((x, y) => x - y)).toEqual([1, 2, 3, 4]);
  });

  test('_formatQueueMeta formats remaining track count and duration', () => {
    const { _formatQueueMeta } = loadQueueHelpers();
    const q = [
      { id: 1, duration: 120 },
      { id: 2, duration: 180 },
      { id: 3, duration: 240 },
    ];
    expect(_formatQueueMeta([], -1)).toBe('');
    expect(_formatQueueMeta(q, 1)).toBe('2 tracks · 7 min');
    expect(_formatQueueMeta([{ id: 9 }], 0)).toBe('1 track');
  });
});

describe('platform-aware file reveal labels', () => {
  test('returns OS-appropriate labels and toasts', () => {
    const { _revealActionLabel, _revealedToastText } = loadRevealHelpers();
    expect(_revealActionLabel('mac')).toBe('Reveal in Finder');
    expect(_revealedToastText('mac')).toBe('Revealed in Finder');
    expect(_revealActionLabel('win')).toBe('Show in Explorer');
    expect(_revealedToastText('win')).toBe('Shown in Explorer');
    expect(_revealActionLabel('linux')).toBe('Show in Files');
    expect(_revealedToastText('linux')).toBe('Opened containing folder');
  });
});

describe('home listening insight formatting', () => {
  test('formats sub-hour daily averages in minutes and never prints 0.0h', () => {
    const _listeningInsight = loadListeningInsight();
    // 0.3h total over 7 days = ~0.043h/day = ~3m/day
    const light = _listeningInsight(65, [0, 0, 0, 0, 0.3, 0, 0]);
    expect(light.textContent).toContain('Fridays');
    expect(light.textContent).toContain('~3m');
    expect(light.textContent).not.toContain('0.0h');

    // Very tiny activity (< 1m/day average) omits the average line
    const tiny = _listeningInsight(1, [0, 0, 0, 0, 0.05, 0, 0]);
    expect(tiny.textContent).toContain('Fridays');
    expect(tiny.textContent).not.toContain('per day');

    // >= 0.1h/day shows hours with one decimal
    const heavy = _listeningInsight(14, [0.5, 0.5, 0.5, 0.5, 1.0, 0.5, 0.5]);
    expect(heavy.textContent).toContain('0.6h');
  });
});

function loadBindArtFallback() {
  const start = apiSource.indexOf('function bindArtFallback(');
  const end = apiSource.indexOf('function svgIcon(');
  if (start < 0 || end <= start) throw new Error('bindArtFallback not found');
  return new Function(`${apiSource.slice(start, end)}\nreturn bindArtFallback;`)();
}

function fakeArtImg(initial = {}) {
  const listeners = {};
  const img = {
    naturalWidth: 0,
    complete: false,
    addEventListener(type, fn) { listeners[type] = fn; },
    emit(type) { if (listeners[type]) listeners[type](); },
    ...initial,
  };
  return img;
}

describe('artwork fallback', () => {
  test('treats the 1x1 no-art PNG as missing art', async () => {
    const bindArtFallback = loadBindArtFallback();
    const img = fakeArtImg();
    const calls = [];
    bindArtFallback(img, function(_el, reason) { calls.push([this, reason]); });
    img.naturalWidth = 1;
    img.emit('load');
    await Promise.resolve();
    expect(calls).toEqual([[img, 'noart']]);
  });

  test('keeps real artwork and falls back once on error', async () => {
    const bindArtFallback = loadBindArtFallback();
    const img = fakeArtImg();
    const calls = [];
    bindArtFallback(img, function(_el, reason) { calls.push([this, reason]); });
    img.naturalWidth = 800;
    img.emit('load');
    await Promise.resolve();
    expect(calls).toEqual([]);
    img.emit('error');
    img.emit('error');
    await Promise.resolve();
    expect(calls).toEqual([[img, 'error']]);
  });

  test('defers fallback for an already-complete blank image so callers can attach it first', async () => {
    const bindArtFallback = loadBindArtFallback();
    const img = fakeArtImg({ complete: true, naturalWidth: 1 });
    const events = [];
    bindArtFallback(img, function() { events.push('fallback'); });
    events.push('attached');
    expect(events).toEqual(['attached']);
    await Promise.resolve();
    expect(events).toEqual(['attached', 'fallback']);
  });
});
