import { beforeEach, describe, expect, it } from "vitest";
import {
  consumeStoredReturnTo,
  isFalconRoute,
  resolvePostLoginTarget,
} from "../postLoginTarget";
import { safeInAppPath } from "../safeInAppPath";

const FALCON_PATHS = [
  "/dashboard/falcon-ai",
  "/dashboard/falcon-ai/",
  "/dashboard/falcon-ai/abc",
  "/dashboard/falcon-ai?tab=chat#top",
  "/Dashboard/Falcon-AI",
  "/DASHBOARD/FALCON-AI/abc",
  "/dashboard%2Ffalcon-ai",
  "/dashboard/falcon%2Dai",
  "/dashboard//falcon-ai",
  // Dot segments are resolved before matching.
  "/dashboard/x/../falcon-ai",
  "/dashboard/x/%2e%2e/falcon-ai",
  "/dashboard/./falcon-ai",
  "/dashboard/settings/connectors",
  "/dashboard/settings/connectors/github",
  "/dashboard/settings/falcon-ai-connectors",
];

const OTHER_PATHS = [
  "/dashboard/falcon-ai-x",
  "/dashboard/get-started",
  "/dashboard/develop",
  "/dashboard/settings/members",
  "/dashboard/settings/connectorsx",
  "/mcp/authorize?request_id=x",
  "/x?utm_source=a&d=50%",
  "/falcon-ai",
];

describe("isFalconRoute", () => {
  it.each(FALCON_PATHS)("matches %s", (path) => {
    expect(isFalconRoute(path)).toBe(true);
  });

  it.each(OTHER_PATHS)("does not match %s", (path) => {
    expect(isFalconRoute(path)).toBe(false);
  });

  it.each(["", null, undefined, 42, "/%E0", "/50%25"])(
    "does not throw for %j",
    (path) => {
      expect(() => isFalconRoute(path)).not.toThrow();
    },
  );
});

describe("resolvePostLoginTarget on self-hosted", () => {
  const resolve = (raw) => resolvePostLoginTarget(raw, { isOSS: true });

  it.each(FALCON_PATHS)("drops the Falcon AI page %s", (path) => {
    expect(resolve(path)).toBeNull();
  });

  it.each(OTHER_PATHS)("keeps the in-app path %s", (path) => {
    expect(resolve(path)).toBe(safeInAppPath(path));
    expect(resolve(path)).not.toBeNull();
  });

  it.each([
    // Malformed percent sequences.
    "/%E0",
    "/dashboard/%",
    // A pathname that decodes differently a second time.
    "/dashboard%252Ffalcon-ai",
    "/%252F%252Fhost",
    "/50%25",
  ])("drops %j without throwing", (raw) => {
    expect(() => resolve(raw)).not.toThrow();
    expect(resolve(raw)).toBeNull();
  });

  it.each([
    ["/\\host"],
    ["/\t/host"],
    ["/%2F/host"],
    ["//host"],
    ["https://host"],
    // eslint-disable-next-line no-script-url -- Non-http schemes must be rejected.
    ["javascript:alert(1)"],
    ["data:text/html,x"],
    [""],
    [null],
    [undefined],
    [42],
  ])("still rejects %j like safeInAppPath", (raw) => {
    expect(resolve(raw)).toBeNull();
  });

  it("reduces a same-origin absolute URL to its path", () => {
    expect(resolve(`${window.location.origin}/dashboard/develop?x=1`)).toBe(
      "/dashboard/develop?x=1",
    );
  });
});

describe("resolvePostLoginTarget off self-hosted", () => {
  it.each([
    ["/dashboard/observe?tab=runs"],
    ["/mcp/authorize?request_id=x"],
    ["/dashboard/falcon-ai"],
    ["/dashboard/falcon-ai/abc"],
    ["/Dashboard/Falcon-AI"],
    ["/dashboard%2Ffalcon-ai"],
    ["/dashboard/x/../falcon-ai"],
    ["/dashboard/settings/connectors"],
    ["/dashboard/settings/falcon-ai-connectors"],
    ["/%252F%252Fhost"],
    ["/dashboard%252Ffalcon-ai"],
    ["/50%25"],
    ["/%E0"],
    ["/%2F/host"],
    ["//h"],
    ["https://h"],
    ["/\\h"],
    [`${window.location.origin}/dashboard/falcon-ai?x=1`],
    [""],
    [null],
    [undefined],
  ])("returns exactly what safeInAppPath returns for %j", (raw) => {
    expect(resolvePostLoginTarget(raw, { isOSS: false })).toBe(
      safeInAppPath(raw),
    );
    expect(resolvePostLoginTarget(raw)).toBe(safeInAppPath(raw));
  });

  it("keeps the Falcon AI page", () => {
    expect(
      resolvePostLoginTarget("/dashboard/falcon-ai", { isOSS: false }),
    ).toBe("/dashboard/falcon-ai");
  });
});

describe("consumeStoredReturnTo", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("returns the resolved stored path and removes it", () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");

    expect(consumeStoredReturnTo({ isOSS: true })).toBe(
      "/dashboard/observe?tab=runs",
    );
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it.each([
    ["/dashboard/falcon-ai", true],
    ["/dashboard%252Ffalcon-ai", true],
    ["//h", false],
    ["/\\h", false],
  ])("removes a rejected value %j (isOSS=%s)", (stored, isOSS) => {
    localStorage.setItem("redirectUrl", stored);

    expect(consumeStoredReturnTo({ isOSS })).toBeNull();
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("keeps a stored Falcon AI page off self-hosted", () => {
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");

    expect(consumeStoredReturnTo({ isOSS: false })).toBe(
      "/dashboard/falcon-ai",
    );
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("returns null when nothing is stored", () => {
    expect(consumeStoredReturnTo({ isOSS: true })).toBeNull();
    expect(consumeStoredReturnTo()).toBeNull();
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });
});
