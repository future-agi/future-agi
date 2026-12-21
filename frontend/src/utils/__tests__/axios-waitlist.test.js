import { AxiosHeaders } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  clear: vi.fn(),
  session: vi.fn(),
  posthog: vi.fn(),
  contract: vi.fn((res) => Promise.resolve(res)),
}));

vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: h.clear,
  getIsRefreshing: () => false,
  getRefreshToken: () => "synthetic-refresh",
  getRememberMe: () => false,
  hasRefreshCredential: () => true,
  processQueue: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setIsRefreshing: vi.fn(),
  setSession: h.session,
}));
vi.mock("../PostHog/posthog", () => ({ resetPostHogUser: h.posthog }));
vi.mock("src/api/contracts/openapi-contract-lazy", () => ({
  checkRequestContract: (config) => config,
  checkResponseContract: h.contract,
}));

const WAITLIST = "/auth/jwt/waitlist";
const body = (code) => ({
  status: false,
  type: "permission_error",
  code,
  detail: "msg",
  message: "msg",
  error: "msg",
  result: "msg",
});

let replace;
const setPath = (pathname) => {
  replace = vi.fn();
  vi.stubGlobal("location", {
    pathname,
    href: `http://localhost${pathname}`,
    replace,
  });
};

const loadRejected = async () => {
  vi.resetModules();
  const { default: instance } = await import("../axios");
  return instance.interceptors.response.handlers.find((x) => x.rejected)
    .rejected;
};

const forbidden = (url, code = "waitlisted", headers = {}) => {
  const config = { url, method: "get", headers: new AxiosHeaders(headers) };
  return { config, response: { status: 403, config, data: body(code) } };
};

beforeEach(() => {
  vi.clearAllMocks();
  h.contract.mockImplementation((res) => Promise.resolve(res));
  sessionStorage.clear();
  setPath("/dashboard/home");
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("403 waitlisted", () => {
  it("redirects a product call to the waitlist and keeps the session", async () => {
    const rejected = await loadRejected();
    const err = await rejected(forbidden("/model-hub/datasets/")).catch(
      (e) => e,
    );
    expect(replace).toHaveBeenCalledTimes(1);
    expect(replace).toHaveBeenCalledWith(WAITLIST);
    expect(err.code).toBe("waitlisted");
    expect(err.statusCode).toBe(403);
    expect(h.clear).not.toHaveBeenCalled();
    expect(h.session).not.toHaveBeenCalled();
  });

  it("does not log out on user-info", async () => {
    const rejected = await loadRejected();
    await rejected(forbidden("/accounts/user-info/")).catch(() => {});
    expect(h.clear).not.toHaveBeenCalled();
    expect(h.session).not.toHaveBeenCalled();
    expect(h.posthog).not.toHaveBeenCalled();
    expect(window.location.href).toBe("http://localhost/dashboard/home");
  });

  it.each([WAITLIST, "/auth/jwt/setup-org"])(
    "does not navigate when already on %s",
    async (path) => {
      setPath(path);
      const rejected = await loadRejected();
      await rejected(forbidden("/model-hub/datasets/")).catch(() => {});
      expect(replace).not.toHaveBeenCalled();
    },
  );

  it("navigates once for several 403s in one load", async () => {
    const rejected = await loadRejected();
    await Promise.allSettled([
      rejected(forbidden("/model-hub/a/")),
      rejected(forbidden("/model-hub/b/")),
    ]);
    sessionStorage.clear();
    await rejected(forbidden("/model-hub/c/")).catch(() => {});
    expect(replace).toHaveBeenCalledTimes(1);
  });

  it("does not navigate within 10 s of the previous redirect", async () => {
    sessionStorage.setItem("fai_waitlist_redirect_at", String(Date.now()));
    const rejected = await loadRejected();
    await rejected(forbidden("/model-hub/datasets/")).catch(() => {});
    expect(replace).not.toHaveBeenCalled();
  });

  it("navigates again after the cooldown on a fresh load", async () => {
    sessionStorage.setItem(
      "fai_waitlist_redirect_at",
      String(Date.now() - 11_000),
    );
    const rejected = await loadRejected();
    await rejected(forbidden("/model-hub/datasets/")).catch(() => {});
    expect(replace).toHaveBeenCalledTimes(1);
  });

  it("ignores a Context credential", async () => {
    const rejected = await loadRejected();
    await rejected(
      forbidden("/model-hub/skills/consumption/resolve/", "waitlisted", {
        authorization: "Context synthetic-token",
      }),
    ).catch(() => {});
    expect(replace).not.toHaveBeenCalled();
  });

  it("still redirects when the strict contract check rejects", async () => {
    h.contract.mockRejectedValue(new Error("contract mismatch"));
    const rejected = await loadRejected();
    await expect(rejected(forbidden("/model-hub/datasets/"))).rejects.toThrow(
      "contract mismatch",
    );
    expect(replace).toHaveBeenCalledWith(WAITLIST);
  });

  it("logs out on another 403 code from user-info (parity)", async () => {
    const rejected = await loadRejected();
    await rejected(
      forbidden("/accounts/user-info/", "permission_denied"),
    ).catch(() => {});
    expect(replace).not.toHaveBeenCalled();
    expect(h.session).toHaveBeenCalledWith(null);
    expect(h.clear).toHaveBeenCalled();
    expect(window.location.href).toBe("/auth/jwt/login");
  });
});

describe("sentToWaitlistRecently", () => {
  it("is true right after a waitlisted 403 redirect", async () => {
    const rejected = await loadRejected();
    const { sentToWaitlistRecently } = await import("../axios");
    expect(sentToWaitlistRecently()).toBe(false);
    await rejected(forbidden("/model-hub/datasets/")).catch(() => {});
    expect(replace).toHaveBeenCalledWith(WAITLIST);
    expect(sentToWaitlistRecently()).toBe(true);
  });

  it("is false once the cooldown has passed", async () => {
    sessionStorage.setItem(
      "fai_waitlist_redirect_at",
      String(Date.now() - 11_000),
    );
    const { sentToWaitlistRecently } = await import("../axios");
    expect(sentToWaitlistRecently()).toBe(false);
  });

  it("is false when storage is blocked", async () => {
    const { sentToWaitlistRecently } = await import("../axios");
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(sentToWaitlistRecently()).toBe(false);
    vi.mocked(Storage.prototype.getItem).mockRestore();
  });
});
