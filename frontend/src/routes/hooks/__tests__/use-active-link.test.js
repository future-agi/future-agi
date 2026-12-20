import { describe, expect, it } from "vitest";
import { withActiveMatch } from "../use-active-link";

const EPOCH_PAGE = /\/simulate\/environments\/[^/]+\/improvements(\/|$)/;
const epochPage = "/dashboard/simulate/environments/e1/improvements/f1";
const envPage = "/dashboard/simulate/environments/e1";

describe("withActiveMatch", () => {
  it("keeps the path's own answer when the item sets no match", () => {
    expect(withActiveMatch(true, {}, envPage)).toBe(true);
    expect(withActiveMatch(false, {}, envPage)).toBe(false);
  });

  it("lets Epochs claim an Epoch page that sits under an environment", () => {
    expect(withActiveMatch(false, { activeMatch: EPOCH_PAGE }, epochPage)).toBe(
      true,
    );
    expect(
      withActiveMatch(true, { inactiveMatch: EPOCH_PAGE }, epochPage),
    ).toBe(false);
  });

  it("leaves the environment's own pages to Environment", () => {
    expect(withActiveMatch(true, { inactiveMatch: EPOCH_PAGE }, envPage)).toBe(
      true,
    );
    expect(withActiveMatch(false, { activeMatch: EPOCH_PAGE }, envPage)).toBe(
      false,
    );
  });
});
