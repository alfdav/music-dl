const { describe, expect, test } = require('bun:test');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');

const staticDir = join(import.meta.dir, '../tidal_dl/gui/static');
const apiSource = readFileSync(join(staticDir, 'api.js'), 'utf8');
const playerSource = readFileSync(join(staticDir, 'player.js'), 'utf8');
const viewsSource = readFileSync(join(staticDir, 'views.js'), 'utf8');

function loadQualityHelpers() {
  const source = apiSource.match(
    /function _qualityTier\(q, fmt, codec\) \{[\s\S]*?\n\}\n\nfunction qualityClass[\s\S]*?function qualityRank\([^\)]*\) \{[^\n]*\}/,
  );
  if (!source) throw new Error('Codec-aware quality helpers not found');
  return new Function(`${source[0]}\nreturn { _qualityTier, qualityClass, qualityLabel, qualityTitle, qualityRank };`)();
}

function makeTestDom() {
  function classListFor(node) {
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
  function createNode(tag) {
    const node = {
      tag,
      className: '',
      children: [],
      style: {},
      title: '',
      attrs: {},
      appendChild(child) { this.children.push(child); return child; },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        return child;
      },
      addEventListener() {},
      setAttribute(k, v) { this.attrs[k] = String(v); },
      removeAttribute(k) { delete this.attrs[k]; },
      set textContent(v) { this._text = String(v); this.children = []; },
      get textContent() { return (this._text || '') + this.children.map(c => c.textContent).join(''); },
      get firstChild() { return this.children[0] || null; },
      querySelector(sel) {
        const cls = sel.startsWith('.') ? sel.slice(1) : sel;
        const visit = (n) => {
          if (String(n.className || '').split(/\s+/).includes(cls)) return n;
          for (const c of n.children || []) {
            const hit = visit(c);
            if (hit) return hit;
          }
          return null;
        };
        return visit(this);
      },
    };
    node.classList = classListFor(node);
    return node;
  }
  const h = (tag, props = {}, ...children) => {
    const node = createNode(tag);
    Object.assign(node, props);
    children.forEach(c => {
      if (typeof c === 'string' || typeof c === 'number') {
        const t = createNode('#text');
        t.textContent = String(c);
        node.appendChild(t);
      } else if (c) {
        node.appendChild(c);
      }
    });
    return node;
  };
  const textEl = (tag, val, cls) => h(tag, { textContent: val, className: cls || '' });
  return { createNode, h, textEl };
}

function loadTrackRowRenderer(qHelpers, dom) {
  const extractSrc = viewsSource.match(/function _extractFormat\(track\) \{[\s\S]*?\n\}/);
  const rowSrc = viewsSource.match(/function renderTrackRow\(track, num, allTracks\) \{[\s\S]*?\n\}/);
  if (!extractSrc || !rowSrc) throw new Error('renderTrackRow or _extractFormat not found');
  return new Function(
    'state', '_trackKey', 'trackRowUnplayable', 'trackIsPlayable', 'h', 'textEl',
    'qualityLabel', 'qualityClass', 'qualityTitle', 'formatTime', 'svgIcon',
    'ICONS', '_createTrackArtFallback', '_favCache', 'document', 'a11yClick',
    `${extractSrc[0]}\n${rowSrc[0]}\nreturn renderTrackRow;`,
  )(
    { queue: [], queueIndex: -1, playing: false, view: 'library' },
    t => t.path || String(t.id || ''),
    () => false,
    t => !!t.is_local,
    dom.h,
    dom.textEl,
    qHelpers.qualityLabel,
    qHelpers.qualityClass,
    qHelpers.qualityTitle,
    s => String(s || 0),
    () => dom.createNode('span'),
    {},
    () => dom.createNode('div'),
    {},
    { createElementNS: (_, tag) => dom.createNode(tag) },
    () => {},
  );
}

function loadNowPlayingUpdater(qHelpers, dom) {
  const src = playerSource.match(/function updateNowPlaying\(track\) \{[\s\S]*?\n\}/);
  if (!src) throw new Error('updateNowPlaying not found');
  const nowTitle = dom.createNode('div');
  const nowSub = dom.createNode('div');
  const nowArt = dom.createNode('div');
  const nowQuality = dom.createNode('span');
  const doc = {
    querySelector: () => null,
    getElementById: id => (id === 'now-quality' ? nowQuality : null),
    createTextNode: text => dom.h('#text', { textContent: text }),
  };
  const fn = new Function(
    'document', 'setTimeout', 'nowTitle', 'nowSub', 'nowArt', 'h',
    '_updateNowPlayingSourceChip', 'qualityLabel', 'qualityTitle', 'qualityClass',
    '_lyricsTrackOpenable', 'artGradient', 'bindArtFallback', 'queuePanel',
    `${src[0]}\nreturn updateNowPlaying;`,
  )(
    doc,
    cb => cb(),
    nowTitle,
    nowSub,
    nowArt,
    dom.h,
    () => {},
    qHelpers.qualityLabel,
    qHelpers.qualityTitle,
    qHelpers.qualityClass,
    () => false,
    () => 'grad',
    () => {},
    { classList: { contains: () => false } },
  );
  return { updateNowPlaying: fn, nowQuality };
}

function loadQualityTier() {
  return loadQualityHelpers()._qualityTier;
}

describe('local codec quality decisions', () => {
  test('AAC and ALAC in the same M4A container remain distinct', () => {
    const tier = loadQualityTier();

    expect(tier('44100Hz/16bit', 'M4A', 'aac').tier).toBe('Lossy');
    expect(tier('44100Hz/16bit', 'M4A', 'alac').tier).toBe('Lossless');
  });

  test('unknown M4A codec is not guessed from container or bit depth', () => {
    const unknown = loadQualityTier()('44100Hz/16bit', 'M4A', null);
    expect(unknown.tier).toBe('Unknown');
    expect(unknown.desc).not.toMatch(/Lossless|16-bit/);
    expect(unknown.desc).not.toBe('44100Hz/16bit');
  });

  test('Hz/bit is never CD lossless for AAC', () => {
    const aac = loadQualityTier()('44100Hz/16bit', 'M4A', 'aac');
    expect(aac.tier).toBe('Lossy');
    expect(aac.desc).not.toMatch(/Lossless|16-bit|44100Hz\/16bit/);
  });

  test('persisted AAC quality stays Lossy even when codec is omitted', () => {
    expect(loadQualityTier()('AAC', 'M4A', null).tier).toBe('Lossy');
  });

  test('24-bit FLAC is Hi-Res, 16-bit FLAC stays Lossless', () => {
    const tier = loadQualityTier();

    expect(tier('44100Hz/24bit', 'FLAC', 'flac').tier).toBe('Hi-Res');
    expect(tier('44100Hz/16bit', 'FLAC', 'flac').tier).toBe('Lossless');
  });

  test('track table and Now Playing pass the same persisted facts', () => {
    const qHelpers = loadQualityHelpers();
    const dom = makeTestDom();
    const renderTrackRow = loadTrackRowRenderer(qHelpers, dom);
    const { updateNowPlaying, nowQuality } = loadNowPlayingUpdater(qHelpers, dom);

    const cases = [
      {
        name: 'AAC in M4A',
        track: { path: '/lib/aac.m4a', quality: '44100Hz/16bit', format: 'M4A', codec: 'aac', name: 'AAC', artist: 'A', is_local: true },
        expectedTier: 'Lossy',
        expectedClass: 'quality-tag quality-lossy',
      },
      {
        name: 'ALAC in M4A',
        track: { path: '/lib/alac.m4a', quality: '44100Hz/16bit', format: 'M4A', codec: 'alac', name: 'ALAC', artist: 'A', is_local: true },
        expectedTier: 'Lossless',
        expectedClass: 'quality-tag quality-lossless',
      },
      {
        name: 'CD 16-bit FLAC',
        track: { path: '/lib/cd.flac', quality: '44100Hz/16bit', format: 'FLAC', codec: 'flac', name: 'CD', artist: 'A', is_local: true },
        expectedTier: 'Lossless',
        expectedClass: 'quality-tag quality-lossless',
      },
      {
        name: 'Hi-Res 24-bit FLAC',
        track: { path: '/lib/hires.flac', quality: '96000Hz/24bit', format: 'FLAC', codec: 'flac', name: 'HiRes', artist: 'A', is_local: true },
        expectedTier: 'Hi-Res',
        expectedClass: 'quality-tag quality-hires',
      },
    ];

    for (const entry of cases) {
      const row = renderTrackRow(entry.track, 1, [entry.track]);
      const rowTag = row.querySelector('.quality-tag');
      updateNowPlaying(entry.track);

      expect(rowTag.textContent).toBe(entry.expectedTier);
      expect(rowTag.className).toBe(entry.expectedClass);
      expect(nowQuality.textContent).toBe(entry.expectedTier);
      expect(nowQuality.className).toBe(entry.expectedClass);
      expect(rowTag.title).toBe(nowQuality.title);
    }

    // Track table derives format from path when format is omitted so M4A with unknown codec stays Unknown
    const unknownM4aRow = renderTrackRow(
      { path: '/lib/unknown.m4a', quality: '44100Hz/16bit', codec: null, name: 'Unknown', artist: 'A', is_local: true },
      1,
      [],
    );
    const unknownTag = unknownM4aRow.querySelector('.quality-tag');
    expect(unknownTag.textContent).toBe('Unknown');
    expect(unknownTag.className).toBe('quality-tag quality-unknown');
  });

  test('local upgrade ranking never drops the persisted codec fact', () => {
    const helpers = loadQualityHelpers();
    // Codec-sensitive inputs: dropping the codec would rank a 24-bit FLAC as Unknown.
    expect(helpers.qualityRank('44100Hz/24bit', 'FLAC', 'flac')).toBe(3);
    expect(helpers.qualityRank('44100Hz/24bit', 'FLAC', null)).toBe(0);
    expect(helpers.qualityRank('44100Hz/16bit', 'FLAC', 'flac')).toBe(2);
    expect(helpers.qualityRank('96000Hz/24bit', 'FLAC', 'flac')).toBe(4);
    expect(helpers.qualityRank('44100Hz/16bit', 'M4A', 'aac')).toBe(1);
    // Wiring: the call sites pass the codec through.
    expect(apiSource).toContain('qualityRank(track.quality, track.format, track.codec)');
    expect(viewsSource).toContain('qualityRank(mt.quality, mt.format, mt.codec)');
  });
});
