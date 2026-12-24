import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { stripFencedCodeBlocks, visibleAdmissionBody } = require('./admission-fences.cjs');

test('strips standard backtick and tilde fences', () => {
  const input = [
    'Before',
    '```md',
    'Supersedes #100',
    '```',
    'Middle',
    '~~~txt',
    'Supersedes #200',
    '~~~',
    'After',
  ].join('\n');
  assert.equal(stripFencedCodeBlocks(input), 'Before\nMiddle\nAfter');
});

test('supports 0-3 leading spaces on opening and closing fences, ignores 4+ spaces', () => {
  const indented = [
    'Keep 1',
    '   ~~~md',
    'Supersedes #101',
    '  ~~~~   ',
    'Keep 2',
    '    ```',
    'Supersedes #102',
    '    ```',
    'Keep 3',
  ].join('\n');
  assert.equal(
    stripFencedCodeBlocks(indented),
    'Keep 1\nKeep 2\n    ```\nSupersedes #102\n    ```\nKeep 3',
  );
});

test('closing fence must match char, be at least as long, and have no trailing text', () => {
  const input = [
    'Start',
    '````markdown',
    '```',
    'Supersedes #301',
    '~~~~',
    '````not-a-close',
    'Supersedes #302',
    '`````   \t ',
    'End',
  ].join('\n');
  assert.equal(stripFencedCodeBlocks(input), 'Start\nEnd');
});

test('backtick info string containing a backtick does not open a fence, tilde info string may contain tildes', () => {
  const input = [
    '```foo`bar',
    'Supersedes #401',
    '~~~foo~bar',
    'Supersedes #402',
    '~~~',
    'Tail',
  ].join('\n');
  assert.equal(
    stripFencedCodeBlocks(input),
    '```foo`bar\nSupersedes #401\nTail',
  );
});

test('unclosed fence consumes through EOF and handles CRLF', () => {
  const input = 'Top\r\n~~~\r\nSupersedes #501\r\nStill fenced';
  assert.equal(stripFencedCodeBlocks(input), 'Top');
});

test('visibleAdmissionBody strips HTML comments and fenced blocks', () => {
  const body = [
    '<!-- Supersedes #600 -->',
    '```',
    'Supersedes #601',
    '```',
    'Supersedes #602',
  ].join('\n');
  assert.equal(visibleAdmissionBody(body).trim(), 'Supersedes #602');
});
