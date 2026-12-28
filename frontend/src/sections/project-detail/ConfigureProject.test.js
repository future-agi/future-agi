import { describe, expect, it } from "vitest";

import {
  getProjectPiiSettings,
  getSamplingRatePercent,
} from "./ConfigureProject";

describe("getSamplingRatePercent", () => {
  it("converts a numeric sampling_rate fraction to a percent", () => {
    expect(getSamplingRatePercent({ sampling_rate: 0.35 }, "observe")).toBe(35);
    expect(getSamplingRatePercent({ sampling_rate: 0.29 }, "observe")).toBe(29);
    expect(getSamplingRatePercent({ sampling_rate: 0.57 }, "observe")).toBe(57);
    expect(getSamplingRatePercent({ sampling_rate: 0.125 }, "observe")).toBe(
      12.5,
    );
  });

  it("returns 0 for a genuinely-configured 0 sampling_rate", () => {
    expect(getSamplingRatePercent({ sampling_rate: 0 }, "observe")).toBe(0);
  });

  it("falls back while the project hasn't loaded yet (projectDetail nullish)", () => {
    expect(getSamplingRatePercent(undefined, "observe")).toBe(0);
    expect(getSamplingRatePercent(null, "prototype")).toBeUndefined();
  });
});

describe("getProjectPiiSettings", () => {
  it("reads saved PII redaction settings from projectDetail.metadata", () => {
    const customRules = [
      { name: "acct", regex: "ACCT-\\d+", replacement: "[ACCT]" },
    ];
    expect(
      getProjectPiiSettings({
        id: "proj-1",
        metadata: {
          pii_redaction_enabled: true,
          pii_redaction_mode: "hide_io",
          pii_custom_rules: customRules,
        },
      }),
    ).toEqual({
      piiRedactionEnabled: true,
      piiRedactionMode: "hide_io",
      piiCustomRules: customRules,
    });
  });

  it("falls back to defaults when projectDetail or metadata is missing", () => {
    expect(getProjectPiiSettings(undefined)).toEqual({
      piiRedactionEnabled: false,
      piiRedactionMode: "mask_pii",
      piiCustomRules: [],
    });
    expect(getProjectPiiSettings({ id: "proj-2", metadata: {} })).toEqual({
      piiRedactionEnabled: false,
      piiRedactionMode: "mask_pii",
      piiCustomRules: [],
    });
  });

  it("preserves explicit false top-level values without falling through", () => {
    expect(
      getProjectPiiSettings({
        pii_redaction_enabled: false,
        metadata: {
          pii_redaction_enabled: true,
          pii_redaction_mode: "hide_io",
        },
      }),
    ).toEqual({
      piiRedactionEnabled: false,
      piiRedactionMode: "hide_io",
      piiCustomRules: [],
    });
  });
});
