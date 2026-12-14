// Browser proof for a provisioned runner; does not require the application stack.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium } from '@playwright/test';

test('only failed cases publish a masked PNG, including when the spec closes its own context', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'skills-capture-'));
  const out = join(dir, 'masked');
  const html = `<style>body{margin:0}body>*{display:block;box-sizing:border-box;margin:0;width:160px;height:24px}</style>
    <input value="fixture-input"><textarea>fixture-secret</textarea><div>tester@example.invalid</div>
    <span>fixture-key-without-semantic-markup</span><button style="background:lime">Apply</button>
    <div aria-hidden="true" style="background:lime"></div>`;
  try {
    await mkdir(out);
    await writeFile(join(dir, 'package.json'), '{"type":"module"}');
    await writeFile(join(dir, 'playwright.config.mjs'), 'export default { retries: 0, workers: 1 };');
    const fixture = fileURLToPath(new URL('../lib/skills-screenshot-redaction.ts', import.meta.url));
    await writeFile(join(dir, 'capture.spec.ts'), `import { test } from ${JSON.stringify(fixture)};
      test('SKILLS-E2E-901: pass', async ({ page }, info) => {
        await page.setContent(${JSON.stringify(html)});
        await page.screenshot({path: info.outputPath('private.png')});
      });
      test('SKILLS-E2E-902: failure', async ({ page }) => {
        await page.setContent(${JSON.stringify(html)}); throw new Error('fixture failure');
      });
      test('SKILLS-E2E-903: manually owned pages', async ({ browser }) => {
        const contexts = await Promise.all([browser.newContext(), browser.newContext()]);
        try {
          for (const context of contexts) await (await context.newPage()).setContent(${JSON.stringify(html)});
          throw new Error('fixture failure');
        } finally {
          for (const context of contexts) await context.close();
        }
      });`);
    const cli = fileURLToPath(import.meta.resolve('@playwright/test/cli'));
    const run = spawnSync(process.execPath, [cli, 'test', '--reporter=line'], {
      cwd: dir, encoding: 'utf8', env: { ...process.env, SKILLS_FAILURE_SCREENSHOT_DIR: out },
    });
    assert.equal(run.status, 1);
    assert.deepEqual((await readdir(out)).sort(), ['SKILLS-E2E-902-1.png', 'SKILLS-E2E-903-1.png', 'SKILLS-E2E-903-2.png']);
    const browser = await chromium.launch();
    try {
      const reader = await browser.newPage();
      for (const name of await readdir(out)) {
        const pixels = await reader.evaluate(async base64 => {
          const image = new Image();
          image.src = `data:image/png;base64,${base64}`;
          await image.decode();
          const canvas = document.createElement('canvas');
          canvas.width = image.width; canvas.height = image.height;
          const ctx = canvas.getContext('2d'); ctx.drawImage(image, 0, 0);
          return [12, 36, 60, 84, 108, 132].map(y => [...ctx.getImageData(8, y, 1, 1).data]);
        }, (await readFile(join(out, name))).toString('base64'));
        assert.deepEqual(pixels.slice(0, 4), Array(4).fill([255, 0, 255, 255]));
        assert.deepEqual(pixels[4], [0, 255, 0, 255], 'the Apply control remains visible');
        assert.deepEqual(pixels[5], [0, 255, 0, 255], 'an unmasked non-caption area remains visible');
      }
    } finally { await browser.close(); }
  } finally { await rm(dir, { recursive: true, force: true }); }
});
