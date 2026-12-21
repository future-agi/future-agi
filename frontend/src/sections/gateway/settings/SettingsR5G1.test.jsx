import React from "react";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// Source-level guards for the round-5 words ruling (A2): sentence case and
// "Try again" in the Settings area. They fail on the old Title Case copy.
const dir = path.dirname(fileURLToPath(import.meta.url));
const read = (f) => fs.readFileSync(path.join(dir, f), "utf8");

describe("Settings words, round 5", () => {
  it.each([
    [
      "RoutingConfigTab.jsx",
      ["Routing strategy", "Retry configuration"],
      ["Routing Strategy", "Retry Configuration"],
    ],
    [
      "BudgetsConfigTab.jsx",
      [
        "Organization budget",
        "Spend limit (USD)",
        "Budget period",
        "Team budgets",
        "Set budget",
      ],
      [
        "Organization Budget",
        "Spend Limit (USD)",
        "Budget Period",
        "Team Budgets",
        "Set Budget",
      ],
    ],
    [
      "AlertingConfigTab.jsx",
      ["Add channel", "Add rule"],
      ["Add Channel", "Add Rule"],
    ],
    ["GuardrailConfigTab.jsx", ["Pipeline settings"], ["Pipeline Settings"]],
    ["OrgConfigEditor.jsx", ["Save and activate"], ["Save & Activate"]],
    ["ConfigHistoryDrawer.jsx", ["Config history"], ["Config History"]],
    ["ProviderConfigTab.jsx", ["Manage providers"], ["Manage Providers"]],
    ["OrgConfigSection.jsx", ["Open Edit config"], ["Open Edit Config"]],
  ])("%s uses sentence case", (file, good, bad) => {
    const src = read(file);
    for (const g of good) expect(src).toContain(g);
    for (const b of bad) expect(src).not.toContain(b);
  });

  it.each([
    "GatewaySettingsSection.jsx",
    "OrgConfigSection.jsx",
    "ProviderConfigTab.jsx",
    "ConfigHistoryDrawer.jsx",
    "batch/BatchJobsTab.jsx",
  ])("%s says Try again, not Retry, on its buttons", (file) => {
    const src = read(file);
    expect(src).toContain("Try again");
    expect(src).not.toMatch(/actionLabel="Retry"/);
    expect(src).not.toMatch(/>\s*Retry\s*</);
  });
});
