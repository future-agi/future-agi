import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Page, TestInfo } from '@playwright/test';

// Opt-in, Chromium only. Start after login and record only visible page
// frames. We do not retain a Playwright trace or the credentials it carries.
export async function recordJourney(page: Page, info: TestInfo) {
  const client = await page.context().newCDPSession(page);
  const dir = mkdtempSync(join(tmpdir(), 'insights-frames-'));
  const times: number[] = [];
  const filename = (i: number) => `frame-${i}.jpg`;
  client.on('Page.screencastFrame', ({ data, sessionId }) => {
    void client.send('Page.screencastFrameAck', { sessionId }).catch(() => {});
    const now = performance.now();
    if (times.length && now - times[times.length - 1] < 38) return;
    writeFileSync(join(dir, filename(times.length)), Buffer.from(data, 'base64'));
    times.push(now);
  });
  await client.send('Page.startScreencast', { format: 'jpeg', quality: 94 });
  return async () => {
    try {
      await client.send('Page.stopScreencast');
      await client.detach();
      if (times.length === 0) throw new Error('Chromium returned no video frames');
      const list = times.flatMap((time, i) => [
        `file '${filename(i)}'`,
        `duration ${Math.min(5, ((times[i + 1] ?? performance.now()) - time) / 1000)}`,
      ]);
      list.push(`file '${filename(times.length - 1)}'`);
      writeFileSync(join(dir, 'frames.txt'), list.join('\n'));
      const path = info.outputPath('insights.mp4');
      execFileSync('ffmpeg', [
        '-nostdin', '-loglevel', 'error', '-y', '-f', 'concat', '-i', 'frames.txt',
        '-vf', 'fps=25,pad=ceil(iw/2)*2:ceil(ih/2)*2', '-c:v', 'libx264',
        '-pix_fmt', 'yuv420p', '-crf', '16', '-threads', '3', '-movflags', '+faststart', path,
      ], { cwd: dir, timeout: 120_000 });
      await info.attach('signed-in-journey', { path, contentType: 'video/mp4' });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  };
}
