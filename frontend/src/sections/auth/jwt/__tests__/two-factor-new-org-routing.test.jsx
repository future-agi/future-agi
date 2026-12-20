import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const VIEW_PATH = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../two-factor-verify-view.jsx",
);

describe("TwoFactorVerifyView new_org routing", () => {
  it("routes to paths.auth.jwt.setup_org when 2FA verify response has new_org=true", () => {
    const src = fs.readFileSync(VIEW_PATH, "utf8");
    expect(src).toContain(
      "router.push(data?.new_org ? paths.auth.jwt.setup_org : postLoginPath);",
    );
  });
});
