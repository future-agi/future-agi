import { describe, it, expect } from "vitest";
import { buildSettingsCommands } from "../examples";

describe("buildSettingsCommands", () => {
  it("aligns promote and rollback direction with the active workspace profile", () => {
    const stagingCmds = buildSettingsCommands("staging");
    expect(stagingCmds).toContain(
      "fagi settings promote --from development --to staging",
    );
    expect(stagingCmds).toContain(
      "fagi settings rollback --profile staging --plan plan-4b18e09a",
    );

    const prodCmds = buildSettingsCommands("Production");
    expect(prodCmds).toContain(
      "fagi settings promote --from staging --to production",
    );
    expect(prodCmds).toContain(
      "fagi settings rollback --profile production --plan plan-4b18e09a",
    );

    const customCmds = buildSettingsCommands("QA West");
    expect(customCmds).toContain(
      "fagi settings promote --from staging --to qa-west",
    );
    expect(customCmds).toContain(
      "fagi settings rollback --profile qa-west --plan plan-4b18e09a",
    );
  });
});
