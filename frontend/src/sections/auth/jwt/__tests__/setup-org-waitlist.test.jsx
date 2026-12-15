import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import SetupOrganization from "../setup-org";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  globalToast: vi.fn(),
  trackEvent: vi.fn(),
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
    }),
  };
});
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: { signUpCompleted: "signUpCompleted" },
  PropertyName: {},
  trackEvent: mocks.trackEvent,
}));

const ROLE = "Product Manager / Analyst";
const GOAL = "Monitor LLMs and Agents";
const BUILD_LABEL = "What do you want to build or fix with Future AGI?";

const owner = (extra = {}) => ({
  email: "owner@example.test",
  organization_role: "Owner",
  ...extra,
});
const gatedUser = (step) =>
  owner({
    waitlist_status: "waitlisted",
    profiling_step: step,
    org_setup_pending: null,
  });
// pending true: runtime release; null: the env switch went off (no hand-off).
const releasedUser = (pending = true) =>
  owner({
    waitlist_status: pending ? "granted" : null,
    profiling_step: "done",
    org_setup_pending: pending,
  });

const onboarding = (result = {}) => ({
  data: { result: { role: "", goals: [], completed: false, ...result } },
});

let onboardingResult;
const teamGets = () =>
  mocks.get.mock.calls.filter(([url]) => url === endpoints.auth.create_org);
const step = () => new URLSearchParams(window.location.search).get("step");
// The radio input is visually hidden; users click its chip.
const chip = (name) => screen.getByRole("radio", { name }).closest("label");
const continueButton = () =>
  screen.getByRole("button", { name: "Continue", exact: true });
const onboardingPosts = () =>
  mocks.post.mock.calls.filter(
    ([url]) => url === endpoints.auth.user_onboarding_info,
  );
const errorToasts = () =>
  [...mocks.enqueueSnackbar.mock.calls, ...mocks.globalToast.mock.calls].filter(
    ([, options]) => options?.variant === "error",
  );

function refreshTo(user) {
  auth.refreshUser.mockImplementation(async () => {
    auth.set(user);
    return user;
  });
}

function renderAt(url, user) {
  auth.set(user);
  window.history.replaceState({}, "", url);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SetupOrganization />
    </QueryClientProvider>,
  );
}

async function fillBuildStep(user, text = "  A voice agent  ") {
  await user.type(await screen.findByLabelText(BUILD_LABEL), text);
  await user.click(chip("In production"));
  await user.click(chip("This week"));
}

async function expectTeamStep() {
  expect(await screen.findByText("Collaborate with your team")).toBeVisible();
  expect(step()).toBe("2");
  await waitFor(() =>
    expect(screen.getByLabelText("Organization name")).toHaveValue("Acme"),
  );
  expect(continueButton()).not.toHaveAttribute("aria-busy");
}

beforeEach(() => {
  vi.resetAllMocks();
  localStorage.clear();
  onboardingResult = onboarding();
  mocks.get.mockImplementation(async (url, config) => {
    if (url === endpoints.auth.user_onboarding_info) return onboardingResult;
    if (url === endpoints.auth.create_org && config?.params) {
      return { data: { result: { results: [] } } };
    }
    if (url === endpoints.auth.create_org) {
      return { data: { result: { org_name: "Acme", results: [] } } };
    }
    throw new Error(`Unexpected GET ${url}`);
  });
  mocks.post.mockImplementation(async (_url, payload) => ({
    data: { result: { message: "saved", data: payload } },
  }));
});

afterEach(() => {
  cleanup();
  auth.set(null);
});

describe("setup-org while waitlisted", () => {
  it.each([
    ["role", "0"],
    ["goals", "1"],
    ["building", "3"],
  ])("a missing step opens the server step %s", async (serverStep, want) => {
    renderAt("/auth/jwt/setup-org", gatedUser(serverStep));
    await waitFor(() => expect(step()).toBe(want));
  });

  it("coerces ?step=2 to the server step and never loads or shows the team step", async () => {
    renderAt("/auth/jwt/setup-org?step=2", gatedUser("building"));
    expect(screen.queryByText("Collaborate with your team")).toBeNull();
    expect(await screen.findByText("What are you building?")).toBeVisible();
    expect(step()).toBe("3");
    expect(screen.getByRole("img", { name: "Step 3 of 3" })).toBeVisible();
    expect(screen.queryByText("Collaborate with your team")).toBeNull();
    expect(teamGets()).toHaveLength(0);
  });

  it("sends a user whose profiling is done to the waitlist", async () => {
    renderAt("/auth/jwt/setup-org?step=1", gatedUser("done"));
    await waitFor(() =>
      expect(window.location.pathname).toBe(paths.auth.jwt.waitlist),
    );
    expect(teamGets()).toHaveLength(0);
  });

  it("saves only the role on the role step's Continue, quietly", async () => {
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=0", gatedUser("role"));
    await user.click(await screen.findByText(ROLE));
    await user.click(continueButton());
    expect(await screen.findByText("Tell us about your goals")).toBeVisible();
    expect(step()).toBe("1");
    await waitFor(() => expect(onboardingPosts()).toHaveLength(1));
    expect(onboardingPosts()[0][1]).toEqual({ role: ROLE });
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expect(mocks.globalToast).not.toHaveBeenCalled();
    expect(mocks.trackEvent).not.toHaveBeenCalled();
    expect(auth.refreshUser).not.toHaveBeenCalled();
  });

  it("moves on even when the role-only save fails", async () => {
    mocks.post.mockRejectedValue({ statusCode: 500, message: "boom" });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=0", gatedUser("role"));
    await user.click(await screen.findByText(ROLE));
    await user.click(continueButton());
    expect(await screen.findByText("Tell us about your goals")).toBeVisible();
    await waitFor(() => expect(onboardingPosts()).toHaveLength(1));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(errorToasts()).toHaveLength(0);
  });

  it.each([
    ["Continue", false],
    ["Skip for now", true],
  ])(
    "routes save 1 (%s) from the refreshed profiling step",
    async (action, skipped) => {
      refreshTo(gatedUser("building"));
      onboardingResult = onboarding({ role: ROLE });
      const user = userEvent.setup();
      renderAt("/auth/jwt/setup-org?step=1", gatedUser("goals"));
      if (!skipped) await user.click(await screen.findByText(GOAL));
      await user.click(
        action === "Continue"
          ? await screen.findByRole("button", { name: "Continue" })
          : await screen.findByText(action),
      );
      expect(await screen.findByText("What are you building?")).toBeVisible();
      expect(step()).toBe("3");
      expect(auth.refreshUser).toHaveBeenCalledTimes(1);
      expect(onboardingPosts()[0][1]).toEqual({
        role: ROLE,
        goals: skipped ? [] : [GOAL],
      });
      expect(teamGets()).toHaveLength(0);
    },
  );

  it("save 1 to a done profile goes to the waitlist", async () => {
    refreshTo(gatedUser("done"));
    onboardingResult = onboarding({ role: ROLE });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=1", gatedUser("goals"));
    await user.click(await screen.findByRole("button", { name: "Continue" }));
    await waitFor(() =>
      expect(window.location.pathname).toBe(paths.auth.jwt.waitlist),
    );
  });

  it.each([true, null])(
    "save 1 for a user released mid-flow opens a loaded team step (pending %s)",
    async (pending) => {
      refreshTo(releasedUser(pending));
      onboardingResult = onboarding({ role: ROLE });
      const user = userEvent.setup();
      renderAt("/auth/jwt/setup-org?step=1", gatedUser("goals"));
      await user.click(await screen.findByRole("button", { name: "Continue" }));
      await expectTeamStep();
      expect(teamGets().length).toBeGreaterThan(0);
    },
  );

  it("keeps the user on goals with an inline error when the refresh fails", async () => {
    auth.refreshUser.mockRejectedValue(new Error("network"));
    onboardingResult = onboarding({ role: ROLE });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=1", gatedUser("goals"));
    await user.click(await screen.findByRole("button", { name: "Continue" }));
    expect(
      await screen.findByText("Couldn't continue. Try again."),
    ).toBeVisible();
    expect(step()).toBe("1");
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();
    expect(errorToasts()).toHaveLength(0);
  });

  it("enables Continue only once all three answers are set and caps the text", async () => {
    onboardingResult = onboarding({ role: ROLE });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    const text = await screen.findByLabelText(BUILD_LABEL);
    expect(screen.getByText("0/200")).toBeVisible();
    expect(continueButton()).toBeDisabled();
    await user.type(text, "hello");
    expect(screen.getByText("5/200")).toBeVisible();
    expect(continueButton()).toBeDisabled();
    await user.click(chip("Prototype"));
    expect(continueButton()).toBeDisabled();
    await user.click(chip("Just exploring"));
    expect(continueButton()).toBeEnabled();
    await user.clear(text);
    await user.click(text);
    await user.paste("😀".repeat(205));
    expect(Array.from(text.value)).toHaveLength(200);
    expect(screen.getByText("200/200")).toBeVisible();
  });

  it("save 2 sends role and the build answers only, then goes to the waitlist", async () => {
    refreshTo(gatedUser("done"));
    onboardingResult = onboarding({ role: ROLE, goals: [GOAL] });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    await fillBuildStep(user);
    await user.click(continueButton());
    await waitFor(() =>
      expect(window.location.pathname).toBe(paths.auth.jwt.waitlist),
    );
    expect(onboardingPosts()).toHaveLength(1);
    const body = onboardingPosts()[0][1];
    expect(body).toEqual({
      role: ROLE,
      building: "A voice agent",
      stage: "production",
      needed_by: "this_week",
    });
    expect("goals" in body).toBe(false);
    expect(auth.refreshUser).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expect(mocks.globalToast).not.toHaveBeenCalled();
    expect(mocks.trackEvent).not.toHaveBeenCalled();
  });

  it.each([true, null])(
    "save 2 for a user released mid-flow opens a loaded team step (pending %s)",
    async (pending) => {
      refreshTo(releasedUser(pending));
      onboardingResult = onboarding({ role: ROLE });
      const user = userEvent.setup();
      renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
      await fillBuildStep(user);
      expect(teamGets()).toHaveLength(0);
      await user.click(continueButton());
      await expectTeamStep();
    },
  );

  it("save 2 goes to the waitlist when the refresh fails", async () => {
    auth.refreshUser.mockRejectedValue(new Error("network"));
    onboardingResult = onboarding({ role: ROLE });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    await fillBuildStep(user);
    await user.click(continueButton());
    await waitFor(() =>
      expect(window.location.pathname).toBe(paths.auth.jwt.waitlist),
    );
    expect(errorToasts()).toHaveLength(0);
  });

  it("a 400 after the switch went off re-reads the user and opens the team step", async () => {
    refreshTo(releasedUser(null));
    onboardingResult = onboarding({ role: ROLE });
    mocks.post.mockRejectedValue({
      statusCode: 400,
      message: "building: Unknown field.",
      details: { building: ["Unknown field."] },
    });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    await fillBuildStep(user);
    await user.click(continueButton());
    await expectTeamStep();
    expect(screen.queryByText("Unknown field.")).toBeNull();
  });

  it("shows a server field error from details, never the prefixed message", async () => {
    refreshTo(gatedUser("building"));
    onboardingResult = onboarding({ role: ROLE });
    mocks.post.mockRejectedValue({
      statusCode: 400,
      message: "building: Tell us a bit more.",
      details: { building: ["Tell us a bit more."] },
    });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    await fillBuildStep(user);
    await user.click(continueButton());
    expect(await screen.findByText("Tell us a bit more.")).toBeVisible();
    expect(screen.queryByText("building: Tell us a bit more.")).toBeNull();
    expect(step()).toBe("3");
    expect(errorToasts()).toHaveLength(0);
  });

  it("Back on the build step returns to goals", async () => {
    onboardingResult = onboarding({ role: ROLE });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    await user.click(await screen.findByRole("button", { name: "Back" }));
    expect(await screen.findByText("Tell us about your goals")).toBeVisible();
    expect(step()).toBe("1");
  });

  it("prefills a cold return and sends the saved role", async () => {
    refreshTo(gatedUser("done"));
    onboardingResult = onboarding({
      role: "pm",
      goals: [GOAL],
      building: "Saved idea",
      stage: "prototype",
      needed_by: "this_month",
    });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    expect(await screen.findByLabelText(BUILD_LABEL)).toHaveValue("Saved idea");
    expect(screen.getByRole("radio", { name: "Prototype" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "This month" })).toBeChecked();
    await user.click(continueButton());
    await waitFor(() => expect(onboardingPosts()).toHaveLength(1));
    expect(onboardingPosts()[0][1]).toEqual({
      role: "pm",
      building: "Saved idea",
      stage: "prototype",
      needed_by: "this_month",
    });
  });
});

describe("setup-org build answers across save 1", () => {
  it("keeps saved build answers after Back and save 1", async () => {
    refreshTo(gatedUser("building"));
    onboardingResult = onboarding({
      role: ROLE,
      goals: [GOAL],
      building: "Saved idea",
      stage: "prototype",
      needed_by: "this_month",
    });
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=3", gatedUser("building"));
    await user.click(await screen.findByRole("button", { name: "Back" }));
    await user.click(await screen.findByRole("button", { name: "Continue" }));
    expect(await screen.findByLabelText(BUILD_LABEL)).toHaveValue("Saved idea");
    expect(screen.getByRole("radio", { name: "Prototype" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "This month" })).toBeChecked();
    expect(onboardingPosts()[0][1]).toEqual({ role: ROLE, goals: [GOAL] });
  });
});

describe("setup-org when not waitlisted", () => {
  it.each([
    ["/auth/jwt/setup-org", "no step"],
    ["/auth/jwt/setup-org?step=0", "step 0"],
  ])("org setup pending: %s (%s) opens the team step", async (url) => {
    renderAt(url, releasedUser());
    await expectTeamStep();
  });

  it("does not save on the role step's Continue (parity)", async () => {
    const user = userEvent.setup();
    renderAt("/auth/jwt/setup-org?step=0", owner());
    await user.click(await screen.findByText(ROLE));
    await user.click(continueButton());
    expect(await screen.findByText("Tell us about your goals")).toBeVisible();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("shows the team step at ?step=3 (parity)", async () => {
    renderAt("/auth/jwt/setup-org?step=3", owner({ waitlist_status: null }));
    expect(await screen.findByText("Collaborate with your team")).toBeVisible();
    expect(screen.queryByText("What are you building?")).toBeNull();
    expect(step()).toBe("3");
  });

  it("loads the team step for an owner on a fresh mount (parity)", async () => {
    renderAt("/auth/jwt/setup-org?step=2", owner());
    await expectTeamStep();
    await act(async () => {});
    expect(teamGets().filter(([, config]) => !config?.params)).toHaveLength(1);
  });
});
