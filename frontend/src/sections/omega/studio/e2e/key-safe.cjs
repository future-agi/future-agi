/* eslint-env node */
// Key-safe steps for the Studio e2e. A failed step must say which step failed
// without printing the test server's key: Playwright puts an expected
// substring (not.toContain) and a navigation URL (page.goto) into its failure
// message, and the list reporter writes that message to the run's log.
const { sanitizeDiagnostics } = require("./omega-dev.cjs");

/** `text` with every plain and URL-encoded copy of `key` replaced. */
function withoutKey(text, key) {
  let out = String(text ?? "");
  if (!key) return out;
  for (const form of new Set([key, encodeURIComponent(key)])) {
    out = out.split(form).join("[REDACTED]");
  }
  return out;
}

/**
 * Whether `text` holds `key`, as a boolean an assertion compares, so a failed
 * check prints true/false and never the key.
 */
function holdsKey(text, key) {
  if (!key) throw new TypeError("holdsKey needs the key it looks for.");
  return String(text ?? "").includes(key);
}

/** The `t` value of a link's fragment (#connect=<url>&t=<key>), or null. */
function linkKey(url) {
  try {
    return new URLSearchParams(new URL(url).hash.slice(1)).get("t");
  } catch {
    return null;
  }
}

/**
 * page.goto for a link that carries a key. A failed navigation is rethrown
 * with the key taken out of its message and stack.
 */
async function gotoWithKey(page, url, options) {
  try {
    return await page.goto(url, options);
  } catch (error) {
    const message = sanitizeDiagnostics(
      withoutKey(error?.message ?? error, linkKey(url)),
    );
    throw new Error(`Opening a Studio link failed: ${message}`);
  }
}

module.exports = { gotoWithKey, holdsKey, linkKey, withoutKey };
