import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

import EpochMoreMenu, { EpochRowMenu } from "../EpochMoreMenu";
import FixCostTab from "../FixCostTab";
import FixFinishedView from "../FixFinishedView";
import FixHeader from "../FixHeader";
import FixSteps from "../FixSteps";
import RetryButton from "../RetryButton";
import ShipButton from "../ShipButton";
import { Route, Routes } from "react-router-dom";

import {
  displayState,
  endingText,
  epochsBackHref,
  formatTimeRemaining,
  isReadyToShip,
  isStaleForShip,
} from "../fixRunView";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useCapabilities: () => ({
    data: { coding_agent_attempts_enabled: false },
    isLoading: false,
    isError: false,
  }),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));

vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canRun: true, isViewer: false }),
}));

function LocationEcho() {
  const loc = useLocation();
  return (
    <div data-testid="nav-echo">
      {`${loc.pathname}|${JSON.stringify(loc.state)}`}
    </div>
  );
}

function renderWithProviders(
  ui: React.ReactElement,
  initialEntry:
    | string
    | {
        pathname: string;
        state?: unknown;
      } = "/dashboard/simulate/environments/env-fixture/improvements/fix-1",
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[initialEntry]}>
          {children}
          <LocationEcho />
        </MemoryRouter>
      </QueryClientProvider>
    );
  }
  return render(ui, { wrapper: Wrapper });
}

const readyFixture = FIX_RUN_FIXTURES.find(
  (f) => f.id === "fix-ready-archive",
)!;
const runningFixture = FIX_RUN_FIXTURES.find((f) => f.id === "fix-search")!;

describe("EpochLifecycle", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    window.matchMedia = ((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    })) as unknown as typeof window.matchMedia;
  });

  it("formats time remaining honestly and only renders time-left banner when non-null", () => {
    expect(formatTimeRemaining(null)).toBeNull();
    expect(formatTimeRemaining(undefined)).toBeNull();
    expect(formatTimeRemaining(-5)).toBeNull();
    expect(formatTimeRemaining(30)).toBe("Under a minute left");
    expect(formatTimeRemaining(720)).toBe("About 12 min left");
    expect(formatTimeRemaining(3900)).toBe("About 1 h 5 min left");

    const { rerender } = renderWithProviders(
      <FixSteps
        fix={{ ...runningFixture, estimated_seconds_remaining: null }}
      />,
    );
    expect(
      screen.queryByTestId("epoch-time-remaining"),
    ).not.toBeInTheDocument();

    rerender(
      <FixSteps
        fix={{ ...runningFixture, estimated_seconds_remaining: 720 }}
      />,
    );
    expect(screen.getByTestId("epoch-time-remaining")).toHaveTextContent(
      "About 12 min left",
    );
  });

  it("toggles Notify when done while running and hides it once finished", async () => {
    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { notify_me: true } });

    renderWithProviders(
      <FixHeader fix={{ ...runningFixture, notify_me: false }} />,
    );
    const toggle = screen.getByRole("checkbox", { name: "Notify when done" });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${runningFixture.id}/notify/`,
        { enabled: true },
      );
    });
  });

  it("allows verified winner shipping and in-place extend without navigation on out_of_budget and out_of_time", async () => {
    const winnerFix = {
      ...readyFixture,
      state: "out_of_budget",
      continuable: true,
      lineage_spent_credits: 900,
      lineage_budget_credits: 1500,
    };
    expect(isReadyToShip(winnerFix)).toBe(true);
    expect(displayState(winnerFix)).toBe("out_of_budget");

    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { ...winnerFix, state: "queued" } });

    const routePath = `/dashboard/simulate/environments/${winnerFix.environment_id}/improvements/${winnerFix.id}`;
    renderWithProviders(
      <>
        <ShipButton fix={winnerFix} />
        <FixFinishedView fix={winnerFix} tab="trials" onTab={() => {}} />
        <Routes>
          <Route path="*" element={<div data-testid="stay-here" />} />
        </Routes>
      </>,
      {
        pathname: routePath,
        state: {
          back: "/dashboard/simulate/improvements?status=out_of_budget",
          backTo: "/dashboard/simulate/improvements?status=out_of_budget",
        },
      },
    );
    expect(screen.getByTestId("extend-epoch-bar")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Ship Candidate/i }),
    ).toBeEnabled();

    fireEvent.click(
      screen.getByRole("button", { name: "Raise budget and continue" }),
    );
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${winnerFix.id}/continue/`,
        { budget_credits: 2500 },
      );
    });
    expect(screen.getByTestId("stay-here")).toBeInTheDocument();

    // Screen-only finalist: unshippable, shows ending, NO ship button
    const finalistFix = {
      ...readyFixture,
      state: "out_of_budget",
      continuable: true,
      candidates: readyFixture.candidates
        .filter((c) => c.outcome === "finalist")
        .slice(0, 1),
      report: {
        ending: "out_of_budget",
        summary: "Stopped at budget.",
        winner_candidate_id: null,
        stopped_at_budget: { tried: 2, of: 4 },
      },
    };
    expect(isReadyToShip(finalistFix)).toBe(false);

    // Proven winner stays shippable even if a later resumed segment ends stopped / failed / no_improvement
    for (const laterState of ["stopped", "failed", "no_improvement"]) {
      const resumedEnded = { ...readyFixture, state: laterState };
      expect(isReadyToShip(resumedEnded)).toBe(true);
      expect(displayState(resumedEnded)).toBe("ready");
    }
    // Outside attempts ship only when ready
    expect(
      isReadyToShip({
        ...readyFixture,
        state: "stopped",
        request: {
          ...readyFixture.request,
          outside_candidate: { number: 1, limit: 3, summary: "ext-1" },
        },
      }),
    ).toBe(false);
    expect(endingText(finalistFix)).toMatch(/passed its screens/i);
    expect(endingText(finalistFix)).toMatch(/2 of 4 candidates/i);
  });

  it("allows extending both credits and time on out_of_budget", async () => {
    const paused = {
      ...readyFixture,
      state: "out_of_budget",
      continuable: true,
      lineage_spent_credits: 900,
      lineage_budget_credits: 1500,
      candidates: [],
    };
    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { ...paused, state: "queued" } });

    renderWithProviders(<FixFinishedView fix={paused} tab="trials" onTab={() => {}} />);

    fireEvent.mouseDown(screen.getByLabelText("Extra time"));
    fireEvent.click(await screen.findByRole("option", { name: "+30 min" }));

    fireEvent.click(
      screen.getByRole("button", { name: "Extend and continue" }),
    );
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${paused.id}/continue/`,
        { budget_credits: 2500, extra_minutes: 30 },
      );
    });
  });

  it("allows extending time on out_of_time even when credits are already at max 50,000", async () => {
    const maxedOutOfTime = {
      ...readyFixture,
      state: "out_of_time",
      continuable: true,
      spent_credits: 12000,
      lineage_spent_credits: 12000,
      lineage_budget_credits: 50000,
      request: { ...readyFixture.request, budget_credits: 50000 },
      candidates: [],
      report: {
        ending: "out_of_time",
        summary: "Stopped at time limit.",
        winner_candidate_id: null,
      },
    };
    expect(displayState(maxedOutOfTime)).toBe("out_of_time");

    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { ...maxedOutOfTime, state: "queued" } });

    renderWithProviders(
      <FixFinishedView fix={maxedOutOfTime} tab="trials" onTab={() => {}} />,
    );
    expect(screen.getByTestId("extend-epoch-bar")).toBeInTheDocument();
    expect(screen.getByText(/Budget already at max 50,000 credits/i)).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Add time and continue" }),
    );
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${maxedOutOfTime.id}/continue/`,
        { extra_minutes: 60 },
      );
    });
  });

  it("shows unified Spent and Budget for in-place continued runs and split lineage for legacy retried runs in FixCostTab", () => {
    const continuedFix = {
      ...readyFixture,
      spent_credits: 600,
      committed_credits: 600,
      lineage_spent_credits: 1500,
      lineage_budget_credits: 2500,
      request: {
        ...readyFixture.request,
        budget_credits: 1600,
        continued_from_budget_credits: 1500,
        lineage_budget_credits: 2500,
      },
    };
    renderWithProviders(<FixCostTab fix={continuedFix} />);
    expect(screen.getByTestId("cost-This run")).toHaveTextContent(
      "600 credits",
    );
    expect(screen.getByTestId("cost-Total budget")).toHaveTextContent(
      "2,500 credits",
    );
    expect(screen.getByTestId("cost-Total spent")).toHaveTextContent(
      "1,500 credits",
    );
    expect(
      screen.getByText(/Budget raised from 1,500 credits to 2,500 credits/i),
    ).toBeInTheDocument();
  });

  it("shows Spent and Budget without duplicate Total spent when continued in place", () => {
    const inPlaceFix = {
      ...readyFixture,
      retried_from_id: null,
      spent_credits: 900,
      committed_credits: 900,
      lineage_spent_credits: 900,
      lineage_budget_credits: 2500,
      request: {
        ...readyFixture.request,
        budget_credits: 2500,
        continued_from_budget_credits: 1500,
        lineage_budget_credits: 2500,
      },
    };
    renderWithProviders(<FixCostTab fix={inPlaceFix} />);
    expect(screen.getByTestId("cost-Spent")).toHaveTextContent("900 credits");
    expect(screen.getByTestId("cost-Budget")).toHaveTextContent("2,500 credits");
    expect(screen.queryByTestId("cost-Total spent")).not.toBeInTheDocument();
    expect(
      screen.getByText(/Budget raised from 1,500 credits to 2,500 credits/i),
    ).toBeInTheDocument();
  });

  it("renders stale Agent moved on banner, disables ship, and confirms re-check", async () => {
    const staleFix = {
      ...readyFixture,
      agent_moved_on: true,
      current_agent_version: {
        id: "agv-99",
        version_number: 12,
        label: "v12",
        ref: null,
      },
      recheck_preview: {
        reuses_baseline: false,
        baseline_run_id: null,
        baseline_run_number: null,
        steps: 2,
        scenario_count: 8,
        estimated_credits: 240,
        target_agent_version: {
          id: "agv-99",
          version_number: 12,
          label: "v12",
          ref: null,
        },
      },
    };
    expect(isStaleForShip(staleFix)).toBe(true);

    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { ...staleFix, id: "fix-recheck-1" } });

    renderWithProviders(
      <>
        <ShipButton fix={staleFix} />
        <FixFinishedView fix={staleFix} tab="trials" onTab={() => {}} />
      </>,
    );

    expect(screen.getByTestId("stale-recheck-banner")).toHaveTextContent(
      "Agent moved on",
    );
    expect(screen.getByTestId("recheck-preview-summary")).toHaveTextContent(
      /2 steps.*8 scenarios.*240 credits/i,
    );
    expect(
      screen.getByRole("button", { name: /Ship Candidate/i }),
    ).toBeDisabled();

    fireEvent.click(
      screen.getByRole("button", { name: "Re-check the change" }),
    );
    const confirmButtons = await screen.findAllByRole("button", {
      name: "Re-check the change",
    });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${staleFix.id}/recheck/`,
        { notify_me: true },
      );
    });
  });

  it("explains fix_patch_conflict with conflicting files", () => {
    const conflictFix = {
      ...readyFixture,
      state: "failed",
      candidates: [],
      failure: {
        code: "fix_patch_conflict",
        message: "conflict",
        conflicting_files: ["agent.py", "prompt.txt"],
      },
    };
    expect(endingText(conflictFix)).toContain("agent.py, prompt.txt");
  });

  it("supports supersede, dismiss, and reopen in EpochMoreMenu and EpochRowMenu", async () => {
    const postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: { ...readyFixture, closed_as: "superseded" },
    });

    const { rerender } = renderWithProviders(
      <EpochRowMenu fix={readyFixture} />,
    );
    fireEvent.click(screen.getByTestId(`epoch-row-menu-${readyFixture.id}`));
    fireEvent.click(await screen.findByText("Mark superseded"));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${readyFixture.id}/disposition/`,
        { closed_as: "superseded" },
      );
    });

    postSpy.mockClear();
    rerender(
      <EpochMoreMenu fix={{ ...readyFixture, closed_as: "dismissed" }} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(await screen.findByText("Reopen epoch"));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${readyFixture.id}/disposition/`,
        { closed_as: null },
      );
    });
  });

  it("resolves global Epochs breadcrumb from state.back and preserves state across Retry", async () => {
    expect(
      epochsBackHref({
        back: "/dashboard/simulate/improvements?status=ready&search=bot",
      }),
    ).toBe("/dashboard/simulate/improvements?status=ready&search=bot");
    expect(
      epochsBackHref({
        back: { to: "/dashboard/simulate/improvements?env=abc" },
      }),
    ).toBe("/dashboard/simulate/improvements?env=abc");
    expect(epochsBackHref({ back: "//evil.com/phish" })).toBeNull();

    const { unmount } = renderWithProviders(<FixHeader fix={readyFixture} />, {
      pathname: `/dashboard/simulate/environments/${readyFixture.environment_id}/improvements/${readyFixture.id}`,
      state: { back: "/dashboard/simulate/improvements?status=ready" },
    });
    expect(screen.getByTestId("epoch-epochs-crumb")).toHaveAttribute(
      "href",
      "/dashboard/simulate/improvements?status=ready",
    );
    unmount();

    const retryable = {
      ...readyFixture,
      state: "failed",
      retryable: true,
      candidates: [],
    };
    vi.spyOn(axios, "post").mockResolvedValue({
      data: { ...retryable, id: "fix-retried-1" },
    });
    renderWithProviders(<RetryButton fix={retryable} />, {
      pathname: `/dashboard/simulate/environments/${retryable.environment_id}/improvements/${retryable.id}`,
      state: {
        back: "/dashboard/simulate/improvements?status=failed",
        backTo: "/dashboard/simulate/improvements?status=failed",
      },
    });
    fireEvent.click(screen.getByRole("button", { name: /Retry/i }));
    await waitFor(() => {
      expect(screen.getByTestId("nav-echo")).toHaveTextContent(
        "/dashboard/simulate/improvements?status=failed",
      );
    });
  });
});
