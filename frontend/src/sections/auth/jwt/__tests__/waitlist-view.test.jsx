import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import { WAITLIST_LAUNCH_URL } from "src/config-global";
import WaitlistView from "../waitlist-view";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  replace: vi.fn(),
  enqueueSnackbar: vi.fn(),
  globalToast: vi.fn(),
  trackEvent: vi.fn(),
  logout: vi.fn(),
}));

// A user store that re-renders on refreshUser, like the real provider.
const auth = vi.hoisted(() => {
  const listeners = new Set();
  const state = { user: null };
  return {
    state,
    set(user) {
      state.user = user;
      listeners.forEach((listener) => listener());
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    refreshUser: vi.fn(),
  };
});

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.globalToast,
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/auth/hooks", async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    useAuthContext: () => ({
      user: useSyncExternalStore(auth.subscribe, () => auth.state.user),
      refreshUser: auth.refreshUser,
      logout: mocks.logout,
    }),
  };
});
vi.mock("src/routes/hooks", () => {
  const router = { replace: mocks.replace, push: vi.fn() };
  return { useRouter: () => router };
});
vi.mock("src/hooks/useDeploymentMode", () => ({
  usePostLoginPath: () => "/dashboard/falcon-ai",
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {
    waitlistViewed: "waitlist_viewed",
    waitlistPostClicked: "waitlist_post_clicked",
    waitlistPostSubmitted: "waitlist_post_submitted",
    waitlistCallClicked: "waitlist_call_clicked",
  },
  PropertyName: {},
  trackEvent: mocks.trackEvent,
}));

const STATUS_URL = "/accounts/waitlist/";
const POST_URL = "/accounts/waitlist/post/";
const BUILDING = "A voice agent for claims & more #1?";
const CALL = "https://cal.example.test/15min";
const CANONICAL = "https://x.com/ana_builds/status/1867902114573";
const BAD_LINK_COPY =
  "Hmm, that link doesn't look like a post on X. Try copying it again. It looks like x.com/yourname/status/123…";
const FORBIDDEN = /restricted|approved|batch|queue position/i;

const user = (extra = {}) => ({
  email: "ana@example.test",
  name: "Ana Lima",
  waitlist_status: "waitlisted",
  profiling_step: "done",
  org_setup_pending: null,
  ...extra,
});
const result = (extra = {}) => ({
  status: "waitlisted",
  post_url: null,
  rejection_reason: null,
  call_url: CALL,
  building: BUILDING,
  ...extra,
});
const ok = (r) => ({ data: { status: true, result: r } });
const apiError = (statusCode, body = {}) => ({ statusCode, ...body });

let statusReply;
const statusGets = () =>
  mocks.get.mock.calls.filter(([url]) => url === STATUS_URL);
const toasts = () => [
  ...mocks.enqueueSnackbar.mock.calls,
  ...mocks.globalToast.mock.calls,
];
const events = (name) =>
  mocks.trackEvent.mock.calls.filter(([event]) => event === name);
const linkInput = () =>
  screen.getByLabelText("Posted? Paste the link to your post");
const shareButton = () =>
  screen.getByRole("button", { name: "Share my post with the team" });

function renderView(u = user()) {
  auth.set(u);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <WaitlistView />
    </QueryClientProvider>,
  );
}

async function openPaste(ue) {
  await ue.click(await screen.findByRole("link", { name: "Post on X" }));
  return linkInput();
}

beforeEach(() => {
  vi.resetAllMocks();
  statusReply = () => ok(result());
  mocks.get.mockImplementation(async (url) => {
    if (url === STATUS_URL) return statusReply();
    throw new Error(`Unexpected GET ${url}`);
  });
  auth.refreshUser.mockImplementation(async () => auth.state.user);
  mocks.logout.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("WaitlistView endpoints", () => {
  it("uses the waitlist status and post paths", () => {
    expect(endpoints.auth.waitlistStatus).toBe(STATUS_URL);
    expect(endpoints.auth.waitlistPost).toBe(POST_URL);
  });
});

describe("WaitlistView states", () => {
  it("renders the default state with an exact Post on X intent link", async () => {
    renderView();
    expect(
      await screen.findByText(
        "Thanks for signing up — you're on the early-access list!",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Early access")).toBeInTheDocument();
    const text = `${BUILDING}\nBuilding it with @FutureAGI_ ${WAITLIST_LAUNCH_URL}`;
    const link = screen.getByRole("link", { name: "Post on X" });
    expect(link).toHaveAttribute(
      "href",
      `https://x.com/intent/post?text=${encodeURIComponent(text)}`,
    );
    expect(link).toHaveAttribute("target", "_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(link).toHaveClass("sg-touch");
    expect(screen.getByTestId("waitlist-post-preview")).toHaveTextContent(
      WAITLIST_LAUNCH_URL.replace("https://", ""),
    );
    expect(screen.getByTestId("waitlist-post-preview")).not.toHaveTextContent(
      "https://",
    );
    expect(screen.getByText("ana@example.test")).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(FORBIDDEN);
    expect(events("waitlist_viewed").at(-1)[1]).toEqual({ state: "default" });
  });

  it("Post on X opens the paste state and tracks the click", async () => {
    const ue = userEvent.setup();
    renderView();
    await openPaste(ue);
    expect(linkInput()).toHaveAttribute("type", "url");
    expect(shareButton()).toHaveClass("sg-touch");
    expect(shareButton()).toBeEnabled();
    expect(events("waitlist_post_clicked")[0][1]).toEqual({
      state: "default",
    });
    expect(events("waitlist_viewed").at(-1)[1]).toEqual({ state: "paste" });
    expect(document.body.textContent).not.toMatch(FORBIDDEN);
    await ue.click(screen.getByRole("button", { name: "Post on X" }));
    expect(
      await screen.findByRole("link", { name: "Post on X" }),
    ).toBeInTheDocument();
  });

  it("renders the fast-tracked state with the canonical post link", async () => {
    statusReply = () =>
      ok(result({ status: "priority_review", post_url: CANONICAL }));
    renderView();
    expect(
      await screen.findByText("Thanks for sharing! You're on the fast track."),
    ).toBeInTheDocument();
    expect(screen.getByText("Fast-tracked")).toHaveClass("sg-badge", "ok");
    const post = screen.getByRole("link", {
      name: "x.com/ana_builds/status/1867902114573",
    });
    expect(post).toHaveAttribute("href", CANONICAL);
    expect(post).toHaveAttribute("target", "_blank");
    expect(screen.queryByRole("link", { name: "Post on X" })).toBeNull();
    expect(screen.queryByLabelText(/Paste the link/)).toBeNull();
    expect(
      screen.getByText("Tip: keep your post public so our team can see it."),
    ).toBeInTheDocument();
    expect(document.body.textContent).toContain("ana@example.test");
    expect(document.body.textContent).not.toMatch(FORBIDDEN);
  });

  it("post not found (post_unavailable) shows its copy", async () => {
    const ue = userEvent.setup();
    statusReply = () => ok(result({ rejection_reason: "post_unavailable" }));
    renderView();
    expect(
      await screen.findByText("We couldn't find your post."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("It may have been deleted or set to private."),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(FORBIDDEN);
    const share = screen.getByRole("button", { name: "Share a new link" });
    expect(share).toHaveClass("sg-touch");
    await ue.click(share);
    expect(linkInput()).toBeInTheDocument();
  });

  it.each(["off_topic", "other", "something_new"])(
    "rejection reason %s shows the default waitlist state",
    async (reason) => {
      statusReply = () => ok(result({ rejection_reason: reason }));
      renderView();
      expect(await screen.findByText("Early access")).toBeInTheDocument();
      expect(
        screen.getByRole("link", { name: "Post on X" }),
      ).toBeInTheDocument();
      expect(screen.queryByText("We couldn't find your post.")).toBeNull();
      expect(events("waitlist_viewed").at(-1)[1]).toEqual({
        state: "default",
      });
      expect(document.body.textContent).not.toMatch(FORBIDDEN);
    },
  );

  it.each([null, "", "http://cal.example.test", "mailto:team@example.test"])(
    "hides the call link for call_url %s",
    async (callUrl) => {
      statusReply = () => ok(result({ call_url: callUrl }));
      renderView();
      await screen.findByRole("link", { name: "Post on X" });
      expect(screen.queryByText(/Book a 15-min chat/)).toBeNull();
    },
  );

  it("tracks the call link click without personal data", async () => {
    const ue = userEvent.setup();
    renderView();
    const call = await screen.findByRole("link", {
      name: "Book a 15-min chat with our team.",
    });
    expect(call).toHaveAttribute("href", CALL);
    expect(call).toHaveAttribute("target", "_blank");
    await ue.click(call);
    expect(events("waitlist_call_clicked")[0][1]).toEqual({
      state: "default",
    });
    const payload = JSON.stringify(mocks.trackEvent.mock.calls);
    expect(payload).not.toContain("ana@example.test");
    expect(payload).not.toContain("voice agent");
  });

  it("shows a retry on a load error other than 404", async () => {
    const ue = userEvent.setup();
    statusReply = () => Promise.reject(apiError(500, { message: "boom" }));
    renderView();
    await ue.click(await screen.findByRole("button", { name: "Retry" }));
    expect(statusGets()).toHaveLength(2);
    expect(toasts()).toHaveLength(0);
  });
});

describe("WaitlistView paste field", () => {
  it.each([
    "x.com/ana_builds",
    "https://X.com/a/status/1",
    "https://x.com/a/status/1#x",
    "https://www.x.com/a/status/1",
    "https://x.com/a/status/0",
  ])("rejects %s inline without a request", async (value) => {
    const ue = userEvent.setup();
    renderView();
    await ue.type(await openPaste(ue), value);
    await ue.click(shareButton());
    expect(await screen.findByText(BAD_LINK_COPY)).toBeInTheDocument();
    expect(linkInput()).toHaveAttribute("aria-invalid", "true");
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("posts the trimmed link and moves to fast-tracked without a reload", async () => {
    const ue = userEvent.setup();
    mocks.post.mockResolvedValue(
      ok(result({ status: "priority_review", post_url: CANONICAL })),
    );
    renderView();
    await ue.type(
      await openPaste(ue),
      "  https://x.com/ana_builds/status/123?s=20  ",
    );
    await ue.click(shareButton());
    expect(mocks.post).toHaveBeenCalledWith(POST_URL, {
      url: "https://x.com/ana_builds/status/123?s=20",
    });
    expect(
      await screen.findByText("Thanks for sharing! You're on the fast track."),
    ).toBeInTheDocument();
    expect(statusGets()).toHaveLength(1);
    expect(events("waitlist_post_submitted")[0][1]).toEqual({
      resubmission: false,
    });
    expect(JSON.stringify(mocks.trackEvent.mock.calls)).not.toContain(
      "ana_builds",
    );
  });

  it("marks a post after a rejection as a resubmission", async () => {
    const ue = userEvent.setup();
    statusReply = () => ok(result({ rejection_reason: "post_unavailable" }));
    mocks.post.mockResolvedValue(
      ok(result({ status: "priority_review", post_url: CANONICAL })),
    );
    renderView();
    await ue.click(
      await screen.findByRole("button", { name: "Share a new link" }),
    );
    await ue.type(linkInput(), "https://x.com/a_b/status/123");
    await ue.click(shareButton());
    await screen.findByText("Thanks for sharing! You're on the fast track.");
    expect(events("waitlist_post_submitted")[0][1]).toEqual({
      resubmission: true,
    });
  });

  it("shows the server field error inline, never the prefixed message or a toast", async () => {
    const ue = userEvent.setup();
    mocks.post.mockRejectedValue(
      apiError(400, {
        code: "invalid",
        message: "url: This post can't be used.",
        details: { url: ["This post can't be used."] },
      }),
    );
    renderView();
    await ue.type(await openPaste(ue), "https://x.com/a_b/status/123");
    await ue.click(shareButton());
    expect(
      await screen.findByText("This post can't be used.", { exact: true }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/url: This post/)).toBeNull();
    expect(toasts()).toHaveLength(0);
  });

  it("shows fixed copy on 429, never the throttle text", async () => {
    const ue = userEvent.setup();
    mocks.post.mockRejectedValue(
      apiError(429, {
        code: "throttled",
        message: "Request was throttled. Expected available in 3599 seconds.",
      }),
    );
    renderView();
    await ue.type(await openPaste(ue), "https://x.com/a_b/status/123");
    await ue.click(shareButton());
    expect(
      await screen.findByText(
        "You've shared a few links already. Try again in a little while.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/throttled/)).toBeNull();
    expect(toasts()).toHaveLength(0);
  });

  it("refetches status and user-info on waitlist_post_not_allowed", async () => {
    const ue = userEvent.setup();
    mocks.post.mockRejectedValue(
      apiError(400, {
        code: "waitlist_post_not_allowed",
        details: { url: ["You can't share a post right now."] },
      }),
    );
    renderView();
    await ue.type(await openPaste(ue), "https://x.com/a_b/status/123");
    await ue.click(shareButton());
    await waitFor(() => expect(auth.refreshUser).toHaveBeenCalled());
    await waitFor(() => expect(statusGets()).toHaveLength(2));
    expect(
      await screen.findByText("You can't share a post right now."),
    ).toBeInTheDocument();
  });

  it("hides the not-allowed error once the refetched status moved on", async () => {
    const ue = userEvent.setup();
    mocks.post.mockRejectedValue(
      apiError(400, {
        code: "waitlist_post_not_allowed",
        details: { url: ["You can't share a post right now."] },
      }),
    );
    renderView();
    await ue.type(await openPaste(ue), "https://x.com/a_b/status/123");
    statusReply = () =>
      ok(result({ status: "priority_review", post_url: CANONICAL }));
    await ue.click(shareButton());
    expect(
      await screen.findByText("Thanks for sharing! You're on the fast track."),
    ).toBeInTheDocument();
    expect(screen.queryByText("You can't share a post right now.")).toBeNull();
  });
});

describe("WaitlistView leaving the screen", () => {
  it("sends a released owner to org setup", async () => {
    renderView(user({ waitlist_status: "granted", org_setup_pending: true }));
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith(
        `${paths.auth.jwt.setup_org}?step=2`,
      ),
    );
    expect(statusGets()).toHaveLength(0);
  });

  it("sends org_setup_pending with a null status to org setup", async () => {
    renderView(user({ waitlist_status: null, org_setup_pending: true }));
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith(
        `${paths.auth.jwt.setup_org}?step=2`,
      ),
    );
  });

  it.each([
    ["env off", { waitlist_status: null, org_setup_pending: null }],
    [
      "granted after setup",
      { waitlist_status: "granted", org_setup_pending: false },
    ],
  ])(
    "sends a user who is not gated (%s) to the post-login path",
    async (_, extra) => {
      statusReply = () => Promise.reject(apiError(404));
      renderView(user(extra));
      await waitFor(() =>
        expect(mocks.replace).toHaveBeenCalledWith("/dashboard/falcon-ai"),
      );
      expect(toasts()).toHaveLength(0);
    },
  );

  it("sends an unfinished profile to its setup-org step", async () => {
    renderView(user({ profiling_step: "building" }));
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith(
        `${paths.auth.jwt.setup_org}?step=3`,
      ),
    );
    expect(statusGets()).toHaveLength(0);
  });

  it("re-reads user-info once when status says granted and moves on", async () => {
    statusReply = () => ok(result({ status: "granted" }));
    auth.refreshUser.mockImplementation(async () => {
      const fresh = user({
        waitlist_status: "granted",
        org_setup_pending: true,
      });
      auth.set(fresh);
      return fresh;
    });
    renderView();
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith(
        `${paths.auth.jwt.setup_org}?step=2`,
      ),
    );
    expect(auth.refreshUser).toHaveBeenCalledTimes(1);
  });

  it("re-reads user-info once on a 404 without a toast", async () => {
    statusReply = () => Promise.reject(apiError(404));
    renderView();
    await waitFor(() => expect(auth.refreshUser).toHaveBeenCalledTimes(1));
    await act(async () => {
      auth.set({ ...auth.state.user });
    });
    expect(auth.refreshUser).toHaveBeenCalledTimes(1);
    expect(toasts()).toHaveLength(0);
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("logs out and navigates to login, with no replace from the screen", async () => {
    const ue = userEvent.setup();
    const location = { ...window.location, href: "" };
    vi.stubGlobal("location", location);
    mocks.logout.mockImplementation(async () => {
      auth.set(null);
      throw new Error("network");
    });
    renderView();
    await ue.click(await screen.findByRole("button", { name: "Log out" }));
    await waitFor(() => expect(location.href).toBe(paths.auth.jwt.login));
    expect(mocks.logout).toHaveBeenCalledTimes(1);
    expect(mocks.replace).not.toHaveBeenCalled();
  });
});

describe("WaitlistView focus refetch", () => {
  it("refreshes user-info and status on focus, throttled to 5 s", async () => {
    let now = 100_000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    renderView();
    await screen.findByRole("link", { name: "Post on X" });
    expect(statusGets()).toHaveLength(1);

    act(() => {
      fireEvent.focus(window);
    });
    await waitFor(() => expect(statusGets()).toHaveLength(2));
    expect(auth.refreshUser).toHaveBeenCalledTimes(1);

    now += 1000;
    act(() => {
      fireEvent.focus(window);
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(auth.refreshUser).toHaveBeenCalledTimes(1);

    now += 5000;
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(statusGets()).toHaveLength(3));
    expect(auth.refreshUser).toHaveBeenCalledTimes(2);
  });
});

// WL-C10: a 403 `waitlisted` sent the tab here, but user-info says not gated
// (tampered, or out of step with the gate). The status read decides.
describe("WaitlistView after a waitlisted 403 redirect", () => {
  const ungated = { waitlist_status: null, org_setup_pending: false };
  const stamp = (ago = 0) =>
    sessionStorage.setItem(
      "fai_waitlist_redirect_at",
      String(Date.now() - ago),
    );

  afterEach(() => sessionStorage.removeItem("fai_waitlist_redirect_at"));

  it("stays and renders the waitlist when the status says waitlisted", async () => {
    stamp();
    renderView(user(ungated));
    expect(
      await screen.findByText(
        "Thanks for signing up — you're on the early-access list!",
      ),
    ).toBeInTheDocument();
    expect(statusGets()).toHaveLength(1);
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(mocks.logout).not.toHaveBeenCalled();
  });

  it("stays and renders the fast track when the status says priority_review", async () => {
    stamp();
    statusReply = () => ok(result({ status: "priority_review" }));
    renderView(user(ungated));
    expect(
      await screen.findByText("Thanks for sharing! You're on the fast track."),
    ).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it.each([
    ["granted", () => ok(result({ status: "granted" }))],
    ["404", () => Promise.reject(apiError(404))],
    ["a server error", () => Promise.reject(apiError(500))],
  ])(
    "leaves to the post-login path when the status read is %s",
    async (_, reply) => {
      stamp();
      statusReply = reply;
      renderView(user(ungated));
      await waitFor(() =>
        expect(mocks.replace).toHaveBeenCalledWith("/dashboard/falcon-ai"),
      );
      expect(statusGets()).toHaveLength(1);
    },
  );

  it("does not read the status when the redirect is older than the cooldown", async () => {
    stamp(11_000);
    renderView(user(ungated));
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith("/dashboard/falcon-ai"),
    );
    expect(statusGets()).toHaveLength(0);
  });

  it("still sends a pending org setup to org setup without a status read", async () => {
    stamp();
    renderView(user({ waitlist_status: "granted", org_setup_pending: true }));
    await waitFor(() =>
      expect(mocks.replace).toHaveBeenCalledWith(
        `${paths.auth.jwt.setup_org}?step=2`,
      ),
    );
    expect(statusGets()).toHaveLength(0);
  });
});


describe("WaitlistView interactive feedback", () => {
  it("lets users open the paste form directly via Paste your link and clarifies preview copy", async () => {
    const ue = userEvent.setup();
    renderView();

    expect(
      await screen.findByText("You can edit it on X before posting."),
    ).toBeInTheDocument();

    await ue.click(screen.getByRole("button", { name: "Paste your link" }));
    expect(linkInput()).toBeInTheDocument();
  });

  it("shows Retrying busy state on the Retry button while refetching after an error", async () => {
    const ue = userEvent.setup();
    let resolveRetry;
    mocks.get
      .mockRejectedValueOnce(new Error("network down"))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );

    renderView();
    const retryBtn = await screen.findByRole("button", { name: "Retry" });
    await ue.click(retryBtn);

    expect(await screen.findByRole("button", { name: "Retrying…" })).toBeDisabled();
    resolveRetry({ data: { result: result() } });
    expect(
      await screen.findByRole("link", { name: "Post on X" }),
    ).toBeInTheDocument();
  });
});
