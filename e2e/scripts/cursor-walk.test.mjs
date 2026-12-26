import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { followCursor } from '../lib/cursor-walk.ts';

// Serve a fixed chain of pages; record the cursor each request sent.
function server(chain) {
  const sent = [];
  const fetchPage = async cursor => {
    sent.push(cursor);
    const page = chain[sent.length - 1];
    if (!page) throw new Error('walk asked past the end of the chain');
    return page;
  };
  return { sent, fetchPage };
}
const page = (values, next) => ({ values, has_more: next !== undefined, next_cursor: next ?? null });
const state = p => p;

test('follows empty continuation pages until has_more=false, past the old 4-page cap', async () => {
  const chain = [page(['alpha', 'beta'], 'c1'), ...Array.from({ length: 23 }, (_, i) => page([], `c${i + 2}`)), page([])];
  const { sent, fetchPage } = server(chain);
  const pages = await followCursor(fetchPage, state, 40);
  assert.equal(pages.length, 25);
  assert.deepEqual(pages.flatMap(p => p.values), ['alpha', 'beta']);
  assert.deepEqual(sent, [undefined, ...Array.from({ length: 24 }, (_, i) => `c${i + 1}`)]);
});

test('collects values spread over productive pages', async () => {
  const { fetchPage } = server([page(['alpha'], 'a'), page(['beta'], 'b'), page([])]);
  const pages = await followCursor(fetchPage, state, 40);
  assert.deepEqual(pages.flatMap(p => p.values), ['alpha', 'beta']);
});

test('a single terminal page ends the walk', async () => {
  const { sent, fetchPage } = server([page(['alpha'])]);
  assert.deepEqual(await followCursor(fetchPage, state, 40), [page(['alpha'])]);
  assert.deepEqual(sent, [undefined]);
});

test('fails at the page bound instead of passing a runaway chain as complete', async () => {
  const { sent, fetchPage } = server(Array.from({ length: 50 }, (_, i) => page([], `c${i}`)));
  await assert.rejects(followCursor(fetchPage, state, 40), /did not reach has_more=false within 40 pages/);
  assert.equal(sent.length, 40);
});

for (const cursors of [['a', 'a'], ['a', 'b', 'a']]) {
  test(`rejects a stalled or cycling cursor ${cursors.join(' -> ')}`, async () => {
    const { fetchPage } = server(cursors.map(c => page([], c)));
    await assert.rejects(followCursor(fetchPage, state, 40), /Stalled or cycling/);
  });
}

test('rejects a nonterminal page without a cursor and a terminal page with one', async () => {
  for (const bad of [{ values: [], has_more: true, next_cursor: null }, { values: [], has_more: true, next_cursor: '' }]) {
    await assert.rejects(followCursor(server([bad]).fetchPage, state, 40), /requires a continuation cursor/);
  }
  await assert.rejects(followCursor(server([{ values: [], has_more: false, next_cursor: 'x' }]).fetchPage, state, 40),
    /next_cursor null/);
  await assert.rejects(followCursor(server([{ values: [], next_cursor: null }]).fetchPage, state, 40), /boolean has_more/);
});

test('rejects a non-positive or fractional page bound', async () => {
  for (const bound of [0, -1, 1.5]) {
    await assert.rejects(followCursor(server([page([])]).fetchPage, state, bound), /Positive integer page bound/);
  }
});

// OBS-E2E-008: the source oracle must stay cheap on a populated ClickHouse and
// the value walks must not cap at a fixed page count.
const parts = readFileSync(new URL('../flows/observe/catalog-voice-values.parts.ts', import.meta.url), 'utf8');

test('voice source oracle reads spans by literal project ids with PREWHERE under FINAL', () => {
  const start = parts.indexOf('FROM spans FINAL');
  assert.ok(start > 0, 'spans oracle not found');
  const query = parts.slice(start, parts.indexOf('}),', start));
  assert.match(query, /WHERE project_id IN \(\{primary:UUID\},\{sibling:UUID\}\)/);
  assert.match(query, /SETTINGS readonly=1,optimize_move_to_prewhere_if_final=1'/);
  assert.doesNotMatch(query, /max_threads|arrayJoin/);
});

test('voice source step has headroom above its span poll and the ceiling counts it', () => {
  assert.match(parts, /const SOURCE_HEADROOM = 10_000;/);
  assert.match(parts, /\}, \{ timeout: POLL\.SPAN_VISIBLE\.timeout \+ SOURCE_HEADROOM \}\);/);
  assert.doesNotMatch(parts, /\}, \{ timeout: POLL\.SPAN_VISIBLE\.timeout \}\);/);
  assert.match(parts, /test\.setTimeout\(\(25 \+ 60 \+ 45 \+ UI_STEPS\[part\] \* 60\) \* 1000\);/);
});

test('voice filter-value walk follows the cursor under the 40-page bound', () => {
  assert.match(parts, /const VALUE_PAGES = 40;/);
  const start = parts.indexOf('const values = async');
  const walk = parts.slice(start, parts.indexOf('return options;', start));
  assert.match(walk, /await followCursor\(/);
  assert.match(walk, /, body => body\.result, VALUE_PAGES\);/);
  assert.doesNotMatch(walk, /i < 4/);
});
