import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "src/utils/test-utils";

import AccountPoolRow from "../AccountPoolRow";
import LiveQuotaSummaryPanel from "../LiveQuotaSummaryPanel";
import ResetLimitDialog from "../ResetLimitDialog";
import { useRefreshPoolAccount } from "../hooks/useAccountPools";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: api,
}));

const HOUR = 3600 * 1000;
const inMs = (ms) => new Date(Date.now() + ms + 500).toISOString();
const EXPIRES = "2027-01-17T12:00:00Z";
const EXPIRES_DAY = new Date(EXPIRES).toLocaleDateString(undefined, {
  day: "numeric",
  month: "short",
});
const AVAILABLE = {
  supported: true,
  state: "available",
  can_reset: true,
  available_count: 2,
  next_expires_at: EXPIRES,
};
const account = (limitReset, extra) => ({
  id: "a1",
  provider: "openai",
  label: "Team Codex",
  auth_type: "oauth",
  scope: "personal",
  status: "active",
  ...extra,
  quota: {
    windows: [
      { name: "5h", used_pct: 92, resets_at: inMs(HOUR + 10 * 60 * 1000) },
      { name: "7d", used_pct: 40, resets_at: inMs(74 * HOUR) },
    ],
    ...extra?.quota,
    limit_reset: limitReset,
  },
});

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(() => {
  vi.clearAllMocks();
  window.sessionStorage.clear();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  api.get.mockRejectedValue({ statusCode: 404 });
});

const row = (limitReset, { extra, ...props } = {}) =>
  render(
    <AccountPoolRow
      mobile
      account={account(limitReset, extra)}
      onToggleScope={vi.fn()}
      onRemove={vi.fn()}
      onResetLimit={vi.fn()}
      {...props}
    />,
  );
const resetButton = () => screen.queryByTestId("pool-reset-limit-btn-a1");

describe("an account's limit resets", () => {
  it.each([
    [AVAILABLE, `2 resets · first expires ${EXPIRES_DAY}`, "on"],
    [
      { ...AVAILABLE, available_count: 1, next_expires_at: null },
      "1 reset",
      "on",
    ],
    [
      { state: "not_needed", available_count: 2 },
      "2 resets · nothing to reset now",
      "off",
    ],
    [{ state: "none", available_count: 0 }, "No resets available", null],
    [
      { state: "cooldown", next_available_at: EXPIRES },
      `Next reset available ${EXPIRES_DAY}`,
      "off",
    ],
    [{ state: "external" }, "Manage resets in Claude", null],
    [{ state: "unknown" }, "Resets not checked", "off"],
    // No number is unknown, never zero.
    [
      { state: "available", available_count: null },
      "Resets not checked",
      "off",
    ],
  ])("%j reads the same in both places", (limitReset, text, button) => {
    const view = row(limitReset);
    expect(screen.getByTestId("pool-resets-a1")).toHaveTextContent(text);
    if (button === null) expect(resetButton()).toBeNull();
    else expect(resetButton().disabled).toBe(button === "off");
    view.unmount();

    render(
      <LiveQuotaSummaryPanel
        accounts={[account(limitReset)]}
        onRefreshUsage={vi.fn()}
      />,
    );
    expect(screen.getByTestId("live-quota-resets-a1").textContent).toBe(text);
  });

  it.each([[undefined], [null], [{ state: "unsupported" }]])(
    "says nothing for %j",
    (limitReset) => {
      row(limitReset);
      expect(screen.queryByTestId("pool-resets-a1")).toBeNull();
      expect(resetButton()).toBeNull();
    },
  );

  it("leads to Claude in a new tab for Claude's own resets", () => {
    row({ state: "external" });
    const link = screen.getByRole("link", { name: "Manage resets in Claude" });
    expect(link).toHaveAttribute("href", "https://claude.ai/settings/usage");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it.each([
    [{ canMutate: false }, /Only someone who manages this account/],
    [{ extra: { paused: true } }, /Resume this account first/],
    [{ extra: { status: "reauth_required" } }, /Reconnect this account first/],
  ])("is off with a reason for %j", async (props, reason) => {
    row(AVAILABLE, props);
    expect(resetButton()).toBeDisabled();
    fireEvent.mouseOver(resetButton().parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
  });

  it.each([
    [true, AVAILABLE],
    [false, AVAILABLE],
    [true, { state: "none", available_count: 0 }],
    [false, { state: "none", available_count: 0 }],
  ])("keeps every action in view (mobile %s, %j)", (mobile, limitReset) => {
    const actions = {
      onViewUsage: vi.fn(),
      onTest: vi.fn(),
      onRefresh: vi.fn(),
      onEditLimits: vi.fn(),
      onTogglePause: vi.fn(),
      onRemove: vi.fn(),
    };
    const reset = { onResetLimit: vi.fn() };
    const props = {
      account: account(limitReset),
      mobile,
      onToggleScope: vi.fn(),
      ...actions,
      ...reset,
    };
    render(
      mobile ? (
        <AccountPoolRow {...props} />
      ) : (
        <table>
          <tbody>
            <AccountPoolRow {...props} />
          </tbody>
        </table>
      ),
    );

    const offered = limitReset === AVAILABLE;
    const labels = [
      "Usage and logs",
      "Test",
      "Refresh",
      ...(offered ? ["Reset limit"] : []),
      "Limits",
      "Pause",
      "Disconnect",
    ];
    const buttons = labels.map((name) => screen.getByRole("button", { name }));
    expect(screen.queryByRole("button", { name: /more actions/i })).toBeNull();
    buttons.forEach((button) => {
      expect(button).toBeEnabled();
      fireEvent.click(button);
    });
    Object.values(actions).forEach((action) =>
      expect(action).toHaveBeenCalledTimes(1),
    );
    expect(reset.onResetLimit).toHaveBeenCalledTimes(offered ? 1 : 0);
  });
});

const KEY = "gateway:limit-reset:a1";
const saved = () => JSON.parse(window.sessionStorage.getItem(KEY));
const openDialog = (acc = account(AVAILABLE), onClose = vi.fn()) => ({
  onClose,
  ...render(<ResetLimitDialog account={acc} onClose={onClose} />, { wrapper }),
});
const confirm = () =>
  fireEvent.click(screen.getByTestId("confirm-reset-limit-btn"));
const result = () => screen.findByTestId("reset-limit-result");
const sentIds = () =>
  api.post.mock.calls.map(([, body]) => body.redeem_request_id);

describe("ResetLimitDialog", () => {
  it("tells what is used, what resets by itself and who shares it", () => {
    openDialog(
      account(AVAILABLE, { scope: "workspace_pool", owner_name: "Ann Admin" }),
    );
    const dialog = screen.getByRole("dialog");
    [
      'Use a limit reset for "Team Codex"?',
      "This uses 1 of 2 resets. It cannot be undone.",
      "5h window: 92% used, resets by itself in 1h 10m",
      "7d window: 40% used, resets by itself in 3d 2h",
      "This reset expires on ",
      "This account is shared with your organization and connected by Ann Admin.",
    ].forEach((text) => expect(dialog).toHaveTextContent(text));
    expect(dialog).not.toHaveTextContent("more than half");
    expect(api.post).not.toHaveBeenCalled();
  });

  it("warns while more than half of the fullest window is left", () => {
    openDialog(
      account(AVAILABLE, {
        quota: { windows: [{ name: "5h", used_pct: 49 }] },
      }),
    );
    expect(
      screen.getByText("You still have more than half of this limit left."),
    ).toBeInTheDocument();
  });

  it("goes by what the provider says now", async () => {
    api.get.mockResolvedValue({
      data: { state: "not_needed", available_count: 2 },
    });
    openDialog();
    expect(
      await screen.findByText(/2 resets · nothing to reset now/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("confirm-reset-limit-btn")).toBeNull();
    expect(api.get.mock.calls[0][0]).toBe(
      "/agentcc/account-pools/a1/limit-reset/",
    );
  });

  it.each([
    ["reset", { available_count: 1 }, "Limit reset. 1 reset left."],
    ["reset", { available_count: 0 }, "Limit reset. No resets left."],
    ["reset", {}, "Limit reset."],
    [
      "already_redeemed",
      {},
      "This reset already went through. Nothing more was used.",
    ],
    ["nothing_to_reset", {}, "Nothing to reset right now. No reset was used."],
    ["no_credit", {}, "No resets are available. Nothing was used."],
    [
      "refused",
      { reason: "Not on this plan." },
      "Not on this plan. No reset was used.",
    ],
  ])("ends with %s %j", async (outcome, extra, message) => {
    api.post.mockResolvedValue({ data: { outcome, ...extra } });
    openDialog();
    confirm();
    expect((await result()).textContent).toBe(message);
    const [url, body, config] = api.post.mock.calls[0];
    expect(url).toBe("/agentcc/account-pools/a1/limit-reset/consume/");
    expect(body.redeem_request_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(config.timeout).toBe(45000);
    expect(screen.queryByTestId("confirm-reset-limit-btn")).toBeNull();
    expect(saved()).toBeNull();
  });

  it("sends one request while it runs, and cannot be closed meanwhile", async () => {
    let answer;
    api.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { onClose } = openDialog();
    confirm();
    confirm();
    await waitFor(() =>
      expect(screen.getByTestId("confirm-reset-limit-btn")).toBeDisabled(),
    );
    expect(saved()).toEqual({ id: sentIds()[0], sent: true });
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
    await act(async () => answer({ data: { outcome: "reset" } }));
    await result();
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "an unconfirmed answer",
      () => Promise.resolve({ data: { outcome: "unconfirmed" } }),
    ],
    ["an answer it does not know", () => Promise.resolve({ data: "<html>" })],
    [
      "a lost connection",
      () => Promise.reject({ transportCode: "ERR_NETWORK" }),
    ],
    ["a server error", () => Promise.reject({ statusCode: 502 })],
  ])("checks the same attempt again after %s", async (_name, first) => {
    api.post.mockImplementationOnce(first);
    api.post.mockResolvedValueOnce({ data: { outcome: "already_redeemed" } });
    openDialog();
    confirm();
    expect(await result()).toHaveTextContent(
      "We could not confirm the reset. Check again; this will not use a second one.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(async () =>
      expect(await result()).toHaveTextContent("already went through"),
    );
    const [one, two] = sentIds();
    expect(two).toBe(one);
    expect(saved()).toBeNull();
  });

  it("finishes the attempt of before a reload, not a new one", async () => {
    api.post.mockReturnValueOnce(new Promise(() => {}));
    const view = openDialog();
    confirm();
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    view.unmount();

    api.post.mockResolvedValueOnce({ data: { outcome: "reset" } });
    openDialog();
    expect(await result()).toHaveTextContent("We could not confirm");
    confirm();
    await waitFor(async () =>
      expect(await result()).toHaveTextContent("Limit reset."),
    );
    const [one, two] = sentIds();
    expect(two).toBe(one);
  });

  it("finishes the earlier attempt that the server names", async () => {
    const earlier = "11111111-2222-4333-8444-555555555555";
    api.post.mockResolvedValueOnce({
      data: { outcome: "unconfirmed", redeem_request_id: earlier },
    });
    api.post.mockResolvedValueOnce({ data: { outcome: "reset" } });
    openDialog();
    confirm();
    await result();
    expect(saved()).toEqual({ id: earlier, sent: true });
    confirm();
    await waitFor(() => expect(sentIds()[1]).toBe(earlier));
  });

  it("does not wait to spend one after somebody else's reset", async () => {
    api.post.mockRejectedValue({
      statusCode: 409,
      outcome: "reset_in_progress",
    });
    openDialog();
    confirm();
    expect((await result()).textContent).toBe(
      "Somebody is already resetting this account.",
    );
    expect(screen.queryByTestId("confirm-reset-limit-btn")).toBeNull();
    expect(saved()).toBeNull();
  });

  it("keeps an open attempt when a later check is refused", async () => {
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ id: "x1", sent: true }),
    );
    api.post.mockRejectedValue({
      statusCode: 403,
      error: { code: "forbidden", message: "Not allowed." },
    });
    openDialog();
    confirm();
    await waitFor(async () =>
      expect((await result()).textContent).toBe("Not allowed."),
    );
    expect(saved()).toEqual({ id: "x1", sent: true });
  });

  it.each([
    [{ data: { outcome: "refused", reason: "Not now." } }, "Not now."],
    [
      { data: { outcome: "reauth_required" } },
      "This account has to be reconnected before it can be reset.",
    ],
  ])("does not call an open attempt unused after %j", async (answer, text) => {
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ id: "x1", sent: true }),
    );
    api.post.mockResolvedValue(answer);
    openDialog();
    confirm();
    await waitFor(async () => expect((await result()).textContent).toBe(text));
    expect(saved()).toEqual({ id: "x1", sent: true });
  });

  it("starts anew when the server did not start the reset", async () => {
    api.post.mockRejectedValue({
      statusCode: 503,
      error: { code: "reset_not_started", message: "Not recorded." },
    });
    openDialog();
    confirm();
    expect((await result()).textContent).toBe(
      "Not recorded. No reset was used.",
    );
    expect(saved()).toBeNull();
  });

  it("says that nothing was used when a first try is refused", async () => {
    api.post.mockRejectedValue({
      statusCode: 403,
      error: { code: "forbidden", message: "Not allowed." },
    });
    openDialog();
    confirm();
    expect((await result()).textContent).toBe(
      "Not allowed. No reset was used.",
    );
    expect(saved()).toBeNull();
  });

  it("forgets an attempt that was never sent", () => {
    const { onClose } = openDialog();
    expect(saved().sent).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Keep it" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(saved()).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  });
});

describe("useRefreshPoolAccount", () => {
  it("refreshes the account and reads accounts, models and health again", async () => {
    const answer = { models: { status: "ok", count: 16 } };
    api.post.mockResolvedValue({ data: answer });
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { result: hook } = renderHook(() => useRefreshPoolAccount(), {
      wrapper,
    });
    await act(async () => {
      await expect(hook.current.mutateAsync("a1")).resolves.toEqual(answer);
    });
    expect(api.post.mock.calls[0][0]).toBe(
      "/agentcc/account-pools/a1/refresh/",
    );
    expect(invalidate.mock.calls.map(([{ queryKey }]) => queryKey)).toEqual([
      ["gateway", "account-pools"],
      ["gateway", "account-pools", "models"],
      ["gateway", "account-pools", "health"],
    ]);
  });

  it("still renews the sign-in on a gateway without the route", async () => {
    api.post.mockRejectedValueOnce({ statusCode: 404 });
    api.post.mockResolvedValueOnce({ data: {} });
    const { result: hook } = renderHook(() => useRefreshPoolAccount(), {
      wrapper,
    });
    await act(async () => {
      await expect(hook.current.mutateAsync("a1")).resolves.toEqual({
        onlySignIn: true,
      });
    });
    expect(api.post.mock.calls[1][0]).toBe(
      "/agentcc/account-pools/a1/oauth/refresh/",
    );
  });
});
