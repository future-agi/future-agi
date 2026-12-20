/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// .github/scripts/check_committed_files.py rejects any committed blob over
// 5 MiB. Keep the generated contract well under that so a few new endpoints
// cannot push it over the limit again.
const COMMITTED_FILE_CAP_BYTES = 5 * 1024 * 1024;
const GENERATED_CONTRACT_BUDGET_BYTES = Math.floor(
  COMMITTED_FILE_CAP_BYTES * 0.8,
);

describe("generated OpenAPI contract size", () => {
  it("stays well below the committed-file size cap", () => {
    const { size } = fs.statSync(
      path.join(
        process.cwd(),
        "src/api/contracts/openapi-contract.generated.js",
      ),
    );
    expect(size).toBeLessThan(GENERATED_CONTRACT_BUDGET_BYTES);
  });
});
