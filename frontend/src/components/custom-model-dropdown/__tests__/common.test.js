import { describe, expect, it } from "vitest";
import {
  isBlackBackgroundLogo,
  pickerEligibility,
  providerMarkSx,
} from "../common";

describe("custom-model-dropdown/common", () => {
  it("inverts dark-background provider marks only in dark mode", () => {
    expect(
      providerMarkSx(
        { palette: { mode: "dark" } },
        "/assets/provider-logos/openai.svg",
      ),
    ).toEqual({ filter: "invert(1) brightness(2)" });

    expect(
      providerMarkSx(
        { palette: { mode: "light" } },
        "/assets/provider-logos/openai.svg",
      ),
    ).toEqual({});

    expect(isBlackBackgroundLogo("/icons/settings/openai.png")).toBe(true);
  });

  it("resolves managed and BYOK picker eligibility", () => {
    expect(
      pickerEligibility({
        credential_mode: "managed",
        is_available: true,
        payer: "future_agi_credits",
      }),
    ).toEqual({
      mode: "managed",
      selectable: true,
      needsProviderSetup: false,
      payer: "future_agi_credits",
      payerLabel: "Future AGI credits",
    });

    expect(
      pickerEligibility({
        credential_mode: "unavailable",
        is_available: false,
      }).selectable,
    ).toBe(false);
  });
});
