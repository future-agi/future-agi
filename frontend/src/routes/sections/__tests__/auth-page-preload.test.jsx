import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Every lazy page in auth.jsx becomes a stub whose preload is a spy. The pages
// for a path are found through the exported route table, as the router would.
const mocks = vi.hoisted(() => ({ stubs: [] }));

vi.mock("src/utils/lazyWithRetry", () => ({
  default: () => {
    const Page = () => null;
    Page.preload = vi.fn();
    mocks.stubs.push(Page);
    return Page;
  },
}));
vi.mock("src/auth/guard", () => {
  const Pass = ({ children }) => children;
  return {
    AuthGuard: Pass,
    GuestGuard: Pass,
    OssRestrictedGuard: Pass,
    OssSetupGuard: Pass,
  };
});
vi.mock("src/layouts/auth/classic", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => null,
}));

// Evaluate auth.jsx afresh as the first page load at `path` would.
async function loadAt(path) {
  window.history.replaceState(null, "", path);
  mocks.stubs.length = 0;
  vi.resetModules();
  return import("../auth");
}

function pagesOf({ authRoutes }) {
  const jwt = authRoutes[0].children[0];
  const page = (path) => {
    const route = jwt.children.find((child) => child.path === path);
    return route.element.props.children.type;
  };
  return { login: page("login"), register: page("register") };
}

const preloaded = () =>
  mocks.stubs.filter((page) => page.preload.mock.calls.length > 0);

afterEach(() => {
  window.history.replaceState(null, "", "/");
});

describe("preloadAuthPage", () => {
  let auth;
  let login;
  let register;

  beforeEach(async () => {
    auth = await loadAt("/");
    ({ login, register } = pagesOf(auth));
  });

  it.each(["/auth/jwt/login", "/auth/jwt/login/", "/AUTH/JWT/LOGIN"])(
    "preloads only the sign-in page for %s",
    (path) => {
      auth.preloadAuthPage(path);
      expect(login.preload).toHaveBeenCalledOnce();
      expect(preloaded()).toEqual([login]);
    },
  );

  it("preloads only the sign-up page for /auth/jwt/register", () => {
    auth.preloadAuthPage("/auth/jwt/register");
    expect(register.preload).toHaveBeenCalledOnce();
    expect(preloaded()).toEqual([register]);
  });

  it.each([
    "/",
    "/dashboard/falcon-ai",
    "/auth/jwt/forget-password",
    "/auth/jwt/invitation/accept/u/t",
    "/auth/jwt/setup-org",
    undefined,
    null,
    42,
  ])("preloads nothing for %s", (path) => {
    auth.preloadAuthPage(path);
    expect(preloaded()).toEqual([]);
  });
});

describe("auth routes module", () => {
  it("preloads nothing when the first page is not an auth page", async () => {
    await loadAt("/");
    expect(mocks.stubs.length).toBeGreaterThan(0);
    expect(preloaded()).toEqual([]);
  });

  it.each([
    ["/auth/jwt/login", "login"],
    ["/auth/jwt/register", "register"],
  ])("preloads the page once when the first page is %s", async (path, name) => {
    const auth = await loadAt(path);
    const page = pagesOf(auth)[name];
    expect(page.preload).toHaveBeenCalledOnce();
    // Uncounted, so index.html keeps its reload recovery during boot.
    expect(page.preload).toHaveBeenCalledWith({ countAsHover: false });
    expect(preloaded()).toEqual([page]);
  });

  // The page modules are stubbed here, so this covers auth.jsx's own code
  // only. Side effects of the real login and register modules are left to
  // the reviewed VM or E2E run.
  it("writes no storage from auth.jsx itself", async () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    try {
      const auth = await loadAt("/auth/jwt/login");
      auth.preloadAuthPage("/auth/jwt/login");
      auth.preloadAuthPage("/auth/jwt/register");
      expect(setItem).not.toHaveBeenCalled();
    } finally {
      setItem.mockRestore();
    }
  });
});
