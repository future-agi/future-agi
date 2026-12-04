import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// Session replay never records secrets shown on screen: the content that
// shows them carries ph-no-capture (selfHosted.js sets blockClass to it, and
// blocks images inlined as data: URLs, such as the TOTP QR code).
const read = (path: string) => readFileSync(path, "utf8");

// The text between `marker` and the first `until` after it.
const between = (source: string, marker: string, until: string) => {
  const start = source.indexOf(marker);
  expect(start, marker).toBeGreaterThanOrEqual(0);
  const end = source.indexOf(until, start);
  expect(end, until).toBeGreaterThan(start);
  return source.slice(start, end);
};

describe("secrets are excluded from session replay", () => {
  it("the authenticator setup dialog: QR code and manual secret", () => {
    const content = between(
      read("src/sections/settings/Security/TotpSetupDialog.jsx"),
      '<DialogContent className="ph-no-capture">',
      "</DialogContent>",
    );
    expect(content).toContain("setupData.qr_code");
    expect(content).toContain("Or enter this code manually");
  });

  it("the recovery codes dialog", () => {
    const dialog = read("src/sections/settings/Security/RecoveryCodesDialog.jsx");
    expect(dialog).toContain('<DialogContent className="ph-no-capture">');
  });

  it("the share link row, whose title attribute holds the link", () => {
    const row = between(
      read("src/components/share-dialog/ShareDialog.jsx"),
      'className="ph-no-capture"',
      "</Button>",
    );
    expect(row).toContain("title={shareUrl}");
  });
});
