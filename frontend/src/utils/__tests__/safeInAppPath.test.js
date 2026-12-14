import { describe, expect, it } from "vitest";
import { safeInAppPath } from "../safeInAppPath";

describe("safeInAppPath keeps post-login navigation inside the app", () => {
  it.each([
    ["/\\host"],
    ["/\\\\host"],
    ["/\t/host"],
    ["/%09/host"],
    ["/%5Chost"],
    ["/%2F/host"],
    ["//host"],
    ["https://host"],
    // eslint-disable-next-line no-script-url -- Non-http schemes must be rejected.
    ["javascript:alert(1)"],
    // eslint-disable-next-line no-script-url -- Mixed-case schemes must be rejected too.
    ["JaVaScRiPt:alert(1)"],
    ["data:text/html,x"],
    ["vbscript:x"],
    ["/.//host"],
    ["/..//host"],
    [" //host"],
    ["\u0001//host"],
    ["/%E0"],
    [""],
    [null],
    [undefined],
    [42],
  ])("rejects %j", (raw) => {
    expect(safeInAppPath(raw)).toBeNull();
  });

  it.each([
    "/path?x=1#y",
    "/mcp/authorize?request_id=x",
    "/dashboard/get-started",
    "/dashboard/settings/members",
    "/%252F%252Fhost",
  ])("returns the in-app path %s unchanged", (raw) => {
    expect(safeInAppPath(raw)).toBe(raw);
  });

  it("reduces a same-origin absolute URL to its path", () => {
    expect(safeInAppPath(`${window.location.origin}/dashboard?x=1`)).toBe(
      "/dashboard?x=1",
    );
  });
});
