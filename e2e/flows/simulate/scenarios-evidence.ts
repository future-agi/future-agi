import { mkdirSync } from "node:fs";
import { join } from "node:path";
import type { Page } from "@playwright/test";

/**
 * Optional 1440×900 evidence capture for side-by-side prototype verification and showcase media.
 * Strictly a no-op unless E2E_SCREENSHOT_DIR or E2E_RECORD_VIDEO=1 is set in the environment.
 */
export async function prepareEvidenceViewport(page: Page): Promise<void> {
  if (!process.env.E2E_SCREENSHOT_DIR && process.env.E2E_RECORD_VIDEO !== "1") return;
  await page.setViewportSize({ width: 1440, height: 900 });
}

/**
 * Collapse the left builder chat rail ("Collapse chat") when capturing evidence shots/videos
 * so the Scenarios pane matches the prototype's full-width ~1200px layout (1-row toolbar + full columns).
 */
export async function collapseBuilderRailForEvidence(page: Page): Promise<void> {
  if ((!process.env.E2E_SCREENSHOT_DIR && process.env.E2E_RECORD_VIDEO !== "1") || process.env.E2E_KEEP_CHAT_OPEN === "1") return;
  const collapseBtn = page.getByRole("button", { name: "Collapse chat", exact: true });
  if (await collapseBtn.isVisible().catch(() => false)) {
    await collapseBtn.click({ timeout: 10_000 });
    await page.waitForTimeout(200);
  }
}

export async function captureEvidenceShot(page: Page, filename: string): Promise<void> {
  const dir = process.env.E2E_SCREENSHOT_DIR;
  if (!dir) return;
  mkdirSync(dir, { recursive: true });
  await page.screenshot({ path: join(dir, filename) });
}
