#!/usr/bin/env python3
"""Frontend behavioral and contract tests for Work Package E (Imports & Matching)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ImportsAndMatchingFrontendTests(unittest.TestCase):
    def test_e1_add_menu_and_localized_palette_keywords(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        app_js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        palette_js = (ROOT / "static" / "palette.js").read_text(encoding="utf-8")
        metadata_js = (ROOT / "static" / "metadata.js").read_text(encoding="utf-8")

        # Add games menu exposes both LaunchBox and ES-DE directly, keeping Tools -> Artwork & details intact.
        self.assertIn('data-add-action="launchbox"', html)
        self.assertIn('data-add-action="esde"', html)
        self.assertIn('id="metadataButton"', html)
        self.assertIn("openMigrationImport('launchbox'", app_js)
        self.assertIn("openMigrationImport('esde'", app_js)
        self.assertIn("app:palette-import-launchbox", app_js)
        self.assertIn("app:palette-import-esde", app_js)
        self.assertIn("id: 'import-launchbox'", palette_js)
        self.assertIn("id: 'import-esde'", palette_js)
        self.assertIn("function openMigrationImport(", metadata_js)

        # Localized search terms for migration, XML, and gamelist exist in all 5 locales.
        expected_terms = {
            "en": ("migration", "xml", "gamelist"),
            "es": ("migración", "xml", "gamelist"),
            "de": ("migration", "xml", "gamelist"),
            "fr": ("migration", "xml", "gamelist"),
            "pt": ("migração", "xml", "gamelist"),
        }
        for locale, (mig_word, xml_word, gamelist_word) in expected_terms.items():
            data = json.loads((ROOT / "locales" / f"{locale}.json").read_text(encoding="utf-8"))
            lb_kw = data["metadata"]["palette_keywords_launchbox"].lower()
            es_kw = data["metadata"]["palette_keywords_esde"].lower()
            self.assertIn(mig_word, lb_kw, f"{locale} missing LaunchBox migration keyword")
            self.assertIn(xml_word, lb_kw, f"{locale} missing LaunchBox XML keyword")
            self.assertIn(mig_word, es_kw, f"{locale} missing ES-DE migration keyword")
            self.assertIn(xml_word, es_kw, f"{locale} missing ES-DE XML keyword")
            self.assertIn(gamelist_word, es_kw, f"{locale} missing ES-DE gamelist keyword")

    def test_e2_e3_e4_js_pagination_compact_payload_superseded_and_bulk_accept(self):
        script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

// Minimal DOM & window shim to exercise real static/imports.js and static/metadata.js logic in Node.
const elements = new Map();
function makeEl(id, tag = 'div') {
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type: tag === 'input' ? 'text' : '',
    value: '',
    checked: false,
    hidden: false,
    disabled: false,
    open: false,
    dataset: {},
    style: {},
    isConnected: true,
    classList: {
      _set: new Set(),
      add(...c) { c.forEach(x => this._set.add(x)); },
      remove(...c) { c.forEach(x => this._set.delete(x)); },
      toggle(c, force) { if (force === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); } else if (force) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    _innerHTML: '',
    _textContent: '',
    _children: [],
    options: [],
    parentNode: null,
    matches() { return false; },
    remove() {},
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v); },
    get textContent() { return this._textContent; },
    set textContent(v) { this._textContent = String(v); },
    setAttribute(k, v) { this[k] = v; },
    removeAttribute(k) { delete this[k]; },
    getAttribute(k) { return this[k] ?? null; },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener(ev, fn) {
      if (!listeners.has(ev)) return;
      listeners.set(ev, listeners.get(ev).filter(f => f !== fn));
    },
    dispatch(ev, detail = {}) {
      for (const fn of listeners.get(ev) || []) fn({ target: el, currentTarget: el, preventDefault() {}, detail });
    },
    insertBefore(node) { this._children.push(node); return node; },
    appendChild(node) { this._children.push(node); return node; },
    querySelectorAll() { return []; },
    querySelector(sel) { return sel === 'span' ? makeEl('', 'span') : null; },
    scrollIntoView() { el._scrolled = true; },
    focus() { globalThis.document.activeElement = el; el._focused = true; },
    showModal() { el.open = true; },
    close() { el.open = false; el.dispatch('close'); },
    closest() { return null; },
  };
  if (id) elements.set(id, el);
  return el;
}

const rootParent = makeEl('dialogBody');
const ids = [
  'metadataDialog', 'metadataDialogTitle', 'metadataSearchForm', 'metadataQuery', 'metadataResults',
  'metadataStatus', 'metadataProviderFilters', 'metadataCoverage', 'metadataCoverageFacts',
  'syncMetadata', 'autoMatchMetadata', 'searchIgdb', 'searchScreenscraper', 'hashMatchScreenscraper',
  'searchSteamgrid', 'bulkSteamgrid', 'metadataOverwrite',
  'launchboxMigrationSection', 'launchboxMigrationCard', 'launchboxXmlPath', 'launchboxSourceRoot',
  'launchboxDestinationRoot', 'launchboxEmulatorMap', 'launchboxOverwrite', 'browseLaunchBoxXml',
  'previewLaunchBox', 'applyLaunchBox', 'launchboxStatus', 'launchboxReport',
  'esdeImportSection', 'esdeImportCard', 'esdeXmlPath', 'browseEsdeXml', 'previewEsde', 'applyEsde',
  'esdeStatus', 'esdeReport', 'metadataButton', 'toolsButton', 'closeMetadata', 'doneMetadata',
  'a11yConfirmDialog', 'a11yConfirmTitle', 'a11yConfirmMessage', 'a11yConfirmTarget',
  'a11yConfirmConsequence', 'a11yConfirmRetained', 'a11yConfirmRecovery', 'a11yConfirmOk',
  'a11yConfirmCancel', 'a11yConfirmClose',
];
for (const id of ids) makeEl(id, id.includes('Path') || id.includes('Root') ? 'input' : 'div');
elements.get('metadataSearchForm').parentNode = rootParent;
elements.get('launchboxOverwrite').type = 'checkbox';

// Provide dynamic elements created by ensureMatchReviewHosts
for (const id of [
  'metadataReviewPanel', 'matchReviewStartBox', 'matchReviewPolicyNotice', 'matchReviewStartLibrary',
  'matchReviewMissingDb', 'matchReviewDownloadDb', 'matchReviewCounts', 'matchReviewBulkExact',
  'matchReviewBulkLikely', 'matchReviewApply', 'matchReviewFilters', 'matchReviewFieldAllow',
  'matchReviewReplaceExisting', 'matchReviewList', 'matchReviewLoadMore',
]) makeEl(id);

class FakeDialog {}
FakeDialog.prototype.showModal = function() { this.open = true; };
FakeDialog.prototype.close = function() { this.open = false; };
globalThis.HTMLDialogElement = FakeDialog;
globalThis.HTMLElement = Object;
globalThis.Element = Object;
globalThis.CustomEvent = class CustomEvent { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } };
globalThis.MutationObserver = class { observe() {} };
globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, String(v)); } };
globalThis.sessionStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, String(v)); } };
globalThis.location = { search: '', pathname: '/', hash: '', origin: 'http://127.0.0.1:8080' };
globalThis.history = { replaceState() {} };
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.window = globalThis;
globalThis.requestAnimationFrame = fn => fn();
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '0ms' });
globalThis.document = {
  documentElement: { setAttribute() {}, style: {} },
  body: makeEl('body'),
  visibilityState: 'visible',
  activeElement: null,
  getElementById(id) {
    if (id === 'setupCenter') return null;
    if (!elements.has(id)) makeEl(id);
    return elements.get(id);
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl('', tag); },
  addEventListener() {},
  dispatchEvent() {},
};

// Stub fetch for locale load and API calls
const enLocale = JSON.parse(fs.readFileSync(path.resolve('locales/en.json'), 'utf8'));
globalThis.fetch = async (url) => {
  const href = String(url);
  if (href.includes('/locales/')) {
    const text = JSON.stringify(enLocale);
    return { ok: true, status: 200, text: async () => text, json: async () => enLocale };
  }
  return { ok: true, status: 200, text: async () => '{}', json: async () => ({}) };
};

const i18nMod = await import('./static/i18n.js');
await i18nMod.loadLocale('en');
const importsMod = await import('./static/imports.js');
const metadataMod = await import('./static/metadata.js');

// 1. E2: 51-row pagination, bounded page slices, action filters, duplicate NO double-count
const ops51 = [];
for (let i = 1; i <= 48; i++) ops51.push({ action: 'add', source_id: `lb-${i}`, game: { name: `Add ${i}`, path: `/roms/${i}.sfc` } });
ops51.push({ action: 'merge', source_id: 'lb-49', game: { name: 'Merge 49' }, changes: {} });
ops51.push({ action: 'skip', reason: 'duplicate_source', source_id: 'lb-50', game: { name: 'Dup 50' } });
ops51.push({ action: 'exclude', reason: 'import_exclusion', source_id: 'lb-51', game: { name: 'Excl 51' } });

const report51 = {
  preview_token: 'tok-51',
  source_digest: 'dig-51',
  state_revision: 'rev-51',
  counts: {
    total_in_xml: 51,
    added: 48,
    merged: 1,
    duplicates: 1,
    skipped: 1, // duplicate is ALREADY inside skipped!
    excluded: 1,
    skipped_malformed: 2,
  },
  plan: {
    preview_token: 'tok-51',
    source_digest: 'dig-51',
    state_revision: 'rev-51',
    counts: { total_in_xml: 51, added: 48, merged: 1, duplicates: 1, skipped: 1, excluded: 1, skipped_malformed: 2 },
    operations: ops51,
    errors: ['Game row 52: missing ID'],
  },
};

const model = importsMod.buildImportReviewModel(report51);
assert.equal(model.counts.duplicates, 1);
assert.equal(model.counts.skippedTotal, 1);
assert.equal(model.counts.otherSkipped, 0, 'duplicates must NOT be double-counted in otherSkipped');
assert.equal(model.counts.excluded, 1);
assert.equal(model.counts.malformed, 2);
assert.equal(model.errorRows.length, 2); // 1 explicit error + 1 summary for remaining malformed row

// Page 1 shows 50 rows, Page 2 shows the 51st row!
const allRows = importsMod.filterImportOperations(model, 'all');
assert.equal(allRows.length, 51);
const page1 = importsMod.paginateImportRows(allRows, 1, 50);
assert.equal(page1.page, 1);
assert.equal(page1.pages, 2);
assert.equal(page1.start, 1);
assert.equal(page1.end, 50);
assert.equal(page1.rows.length, 50);
const page2 = importsMod.paginateImportRows(allRows, 2, 50);
assert.equal(page2.page, 2);
assert.equal(page2.pages, 2);
assert.equal(page2.start, 51);
assert.equal(page2.end, 51);
assert.equal(page2.rows.length, 1);
assert.equal(page2.rows[0].source_id, 'lb-51');

// Action filters isolate each category cleanly
assert.equal(importsMod.filterImportOperations(model, 'add').length, 48);
assert.equal(importsMod.filterImportOperations(model, 'merge').length, 1);
assert.equal(importsMod.filterImportOperations(model, 'skip').length, 1);
assert.equal(importsMod.filterImportOperations(model, 'exclude').length, 1);
assert.equal(importsMod.filterImportOperations(model, 'error').length, 2);

// 2. E3: Compact apply payload NEVER includes plan, operations, or normalized_games!
const compact = importsMod.buildCompactApplyPayload('/tmp/platforms.xml', report51, { overwrite_fields: false });
assert.deepEqual(Object.keys(compact).sort(), ['options', 'preview_token', 'source_digest', 'state_revision', 'xml_path']);
assert.equal('plan' in compact, false);
assert.equal('operations' in compact, false);
assert.equal('normalized_games' in compact, false);
assert.ok(JSON.stringify(compact).length < 512);

// 3. E3: Superseded late preview response is discarded after form edit!
importsMod.bindLaunchBoxMigration();
elements.get('launchboxXmlPath').value = '/tmp/old.xml';
let resolveFirst;
globalThis.fetch = async (url, opts) => {
  if (String(url).includes('/api/v2/import/launchbox/preview')) {
    return new Promise(resolve => {
      resolveFirst = () => resolve({
        ok: true, status: 200,
        text: async () => JSON.stringify(report51),
        json: async () => report51,
      });
    });
  }
  return { ok: true, status: 200, text: async () => '{}', json: async () => ({}) };
};
const previewPromise = elements.get('previewLaunchBox').onclick();
// User edits path BEFORE first preview returns -> must invalidate & ignore late response!
elements.get('launchboxXmlPath').value = '/tmp/new.xml';
elements.get('launchboxXmlPath').dispatch('input');
resolveFirst();
await previewPromise;
assert.equal(elements.get('applyLaunchBox').hidden, true, 'late preview must not re-enable Apply after form edit');
assert.equal(elements.get('applyLaunchBox').disabled, true, 'late preview must keep Apply disabled');

// 3b. E2: Keyboard focus restoration on import review filter chips and pagination buttons!
const lbReportEl = elements.get('launchboxReport');
let parsedReportButtons = [];
Object.defineProperty(lbReportEl, 'innerHTML', {
  get() { return this._html || ''; },
  set(val) {
    this._html = String(val || '');
    parsedReportButtons = [];
    const btnRe = /<button([^>]*)>([\s\S]*?)<\/button>/g;
    let m;
    while ((m = btnRe.exec(this._html)) !== null) {
      const attrs = m[1];
      const b = makeEl('', 'button');
      const fm = /data-import-filter="([^"]+)"/.exec(attrs);
      if (fm) b.dataset.importFilter = fm[1];
      const pm = /data-import-page="([^"]+)"/.exec(attrs);
      if (pm) b.dataset.importPage = pm[1];
      const ap = /aria-pressed="([^"]+)"/.exec(attrs);
      if (ap) b.setAttribute('aria-pressed', ap[1]);
      b.disabled = /\bdisabled\b/.test(attrs);
      parsedReportButtons.push(b);
    }
  },
});
lbReportEl.querySelectorAll = (sel) => {
  if (sel === '[data-import-filter]') return parsedReportButtons.filter(b => b.dataset.importFilter);
  return [];
};
lbReportEl.querySelector = (sel) => {
  if (sel === '[data-import-page="prev"]') return parsedReportButtons.find(b => b.dataset.importPage === 'prev') || null;
  if (sel === '[data-import-page="next"]') return parsedReportButtons.find(b => b.dataset.importPage === 'next') || null;
  return null;
};

globalThis.fetch = async (url, opts) => {
  const href = String(url);
  if (href.includes('/api/v2/import/launchbox/preview')) {
    return { ok: true, status: 200, text: async () => JSON.stringify(report51), json: async () => report51 };
  }
  return { ok: true, status: 200, text: async () => '{}', json: async () => ({}) };
};
await elements.get('previewLaunchBox').onclick();
// Activate Next on page 1 -> moves to page 2 (last page), Next is now disabled so focus lands on Prev!
const nextBtn1 = lbReportEl.querySelector('[data-import-page="next"]');
assert.ok(nextBtn1 && !nextBtn1.disabled);
nextBtn1.onclick();
const prevBtn2 = lbReportEl.querySelector('[data-import-page="prev"]');
assert.ok(prevBtn2 && !prevBtn2.disabled);
assert.equal(globalThis.document.activeElement, prevBtn2, 'Next on last page must move focus to Prev button');
// Activate Prev on page 2 -> moves back to page 1, Prev is now disabled so focus lands on Next!
prevBtn2.onclick();
const nextBtnBack = lbReportEl.querySelector('[data-import-page="next"]');
assert.ok(nextBtnBack && !nextBtnBack.disabled);
assert.equal(globalThis.document.activeElement, nextBtnBack, 'Prev on first page must move focus to Next button');
// Activate filter chip "add" -> focus stays on the new "add" filter chip!
const addChip = lbReportEl.querySelectorAll('[data-import-filter]').find(b => b.dataset.importFilter === 'add');
assert.ok(addChip);
addChip.onclick();
const activeAddChip = lbReportEl.querySelectorAll('[data-import-filter]').find(b => b.dataset.importFilter === 'add');
assert.equal(globalThis.document.activeElement, activeAddChip, 'activating filter chip must keep focus on that chip');

// 4. E1: Unified opener switches to search panel, hides Match Review, scrolls & focuses file field
const triggerBtn = makeEl('customTrigger', 'button');
elements.get('metadataReviewPanel').hidden = false;
elements.get('metadataSearchForm').hidden = true;
metadataMod.openMigrationImport('esde', triggerBtn);
assert.equal(elements.get('metadataDialog').open, true);
assert.equal(elements.get('metadataReviewPanel').hidden, true);
assert.equal(elements.get('metadataSearchForm').hidden, false);
assert.equal(globalThis.document.activeElement, elements.get('esdeXmlPath'));
assert.equal(elements.get('esdeImportSection')._scrolled, true);

metadataMod.openMigrationImport('launchbox', triggerBtn);
assert.equal(globalThis.document.activeElement, elements.get('launchboxXmlPath'));
assert.equal(elements.get('launchboxMigrationSection')._scrolled, true);

// 4b. E4: openMetadataTools calls /api/v2/metadata/status (not legacy /api/metadata/status)
const requestedUrls = [];
globalThis.fetch = async (url) => {
  requestedUrls.push(String(url));
  const body = { ready: true, game_count: 100 };
  return { ok: true, status: 200, text: async () => JSON.stringify(body), json: async () => body };
};
await metadataMod.openMetadataTools(triggerBtn);
assert.ok(requestedUrls.some(u => u.includes('/api/v2/metadata/status')), `expected /api/v2/metadata/status in ${requestedUrls}`);

// 5. E4: Whole-library match request body uses explicit scope:'library' (tiny JSON < 64 KiB!)
const libBody = metadataMod.buildMatchPreviewRequestBody({});
assert.deepEqual(libBody, { scope: 'library' });
assert.ok(JSON.stringify(libBody).length < 64);
assert.deepEqual(metadataMod.buildMatchPreviewRequestBody({ game_ids: ['g1'] }), { game_ids: ['g1'] });
assert.deepEqual(metadataMod.buildMatchPreviewRequestBody({ import_batch_id: 'b1' }), { import_batch_id: 'b1' });

// 6. E4: Bulk accept 201-item review advances to the 201st item without re-accepting the first 200!
const all201 = Array.from({ length: 201 }, (_, idx) => ({
  game_id: `g-${String(idx + 1).padStart(3, '0')}`,
  class: 'likely',
  score: { title_similarity: 0.95, token_overlap: 0.9, platform_exact: true, reasons: [] },
  current: { title: `Game ${idx + 1}`, platform: 'NES', media_categories: [] },
  proposed: { database_id: String(5000 + idx + 1), title: `Game ${idx + 1}`, platform: 'NES', media_categories: [] },
  alternatives: [],
}));
const serverDecisions = new Map();
let serverRev = 1;
const decisionBatches = [];
globalThis.fetch = async (url, opts = {}) => {
  const href = String(url);
  const method = (opts.method || 'GET').toUpperCase();
  const okJson = (obj, status = 200) => ({ ok: status < 300, status, text: async () => JSON.stringify(obj), json: async () => obj });
  if (href.includes('/api/v2/metadata/matches/preview?') && method === 'GET') {
    const undecidedLikely = all201.filter(i => !serverDecisions.has(i.game_id)).length;
    return okJson({
      preview_id: 'node-201',
      revision: serverRev,
      state: 'ready',
      counts: { auto_applied: 0, exact_review: 0, likely: 201, possible: 0, unmatched: 0 },
      undecided_counts: { exact_review: 0, likely: undecidedLikely, possible: 0, unmatched: 0 },
    });
  }
  if (href.includes('/api/v2/metadata/matches/items?') && method === 'GET') {
    const q = new URL(href, 'http://127.0.0.1:8080').searchParams;
    const limit = Number(q.get('limit') || '50');
    const undecidedOnly = q.get('undecided') === '1';
    let list = all201.map(i => ({ ...i, decision: serverDecisions.get(i.game_id) || null }));
    if (undecidedOnly) list = list.filter(i => !i.decision);
    return okJson({
      preview_id: 'node-201',
      revision: serverRev,
      cursor: null,
      next_cursor: list.length > limit ? 'next' : null,
      total: list.length,
      items: list.slice(0, limit),
    });
  }
  if (href.includes('/api/v2/metadata/matches/decisions') && method === 'POST') {
    const body = JSON.parse(opts.body);
    assert.equal(body.revision, serverRev, 'bulk accept must send current revision');
    assert.ok(body.items.length <= 200, 'bulk accept must respect 200-item decision limit');
    decisionBatches.push(body.items.map(i => i.game_id));
    for (const item of body.items) serverDecisions.set(item.game_id, item);
    serverRev += 1;
    const undecidedLikely = all201.filter(i => !serverDecisions.has(i.game_id)).length;
    return okJson({
      preview_id: 'node-201',
      accepted: body.items.length,
      revision: serverRev,
      undecided_counts: { exact_review: 0, likely: undecidedLikely, possible: 0, unmatched: 0 },
    });
  }
  return okJson({});
};

await metadataMod.openMatchReview({ preview_id: 'node-201' });
// Initial button label shows batch of 200 out of 201 undecided!
assert.match(elements.get('matchReviewBulkLikely').textContent, /200.*201/);
// First bulk accept -> accepts 200, leaves exact 1 undecided!
await elements.get('matchReviewBulkLikely').onclick();
assert.equal(decisionBatches.length, 1);
assert.equal(decisionBatches[0].length, 200);
assert.equal(serverDecisions.size, 200);
assert.equal(elements.get('matchReviewBulkLikely').disabled, false);
assert.match(elements.get('matchReviewBulkLikely').textContent, /\b1\b/);

// Second bulk accept -> accepts ONLY the 201st item without re-accepting any of the first 200!
await elements.get('matchReviewBulkLikely').onclick();
assert.equal(decisionBatches.length, 2);
assert.deepEqual(decisionBatches[1], ['g-201']);
assert.equal(serverDecisions.size, 201);
assert.equal(elements.get('matchReviewBulkLikely').disabled, true);

console.log('FRONTEND_PKG_E_OK');
process.exit(0);
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("FRONTEND_PKG_E_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
