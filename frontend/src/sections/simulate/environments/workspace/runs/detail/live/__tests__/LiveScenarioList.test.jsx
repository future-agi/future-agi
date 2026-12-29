import PropTypes from "prop-types";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { dsTypography } from "src/theme/ds-tokens";
import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import { LIVE_VIEW_FIXTURES } from "src/api/simulate-environments/__mocks__/liveView";

import LiveScenarioList from "../LiveScenarioList";
import * as scenarioListConstants from "../liveScenarioList.constants";
import {
  LIVE_FAILURE_DOMAIN,
  LIVE_SCENARIO_COPY,
  LIVE_SCENARIO_FILTER,
  LIVE_TRIAL_QUERY_PARAM,
  resolveLiveTrialVerdict,
} from "../liveScenarioList.constants";

const testTheme = createTheme({
  palette: palette("light"),
  typography: dsTypography,
  spacing: (factor) => `${0.25 * factor}rem`,
});

function LocationSpy() {
  const location = useLocation();
  return <div data-testid="router-search">{location.search}</div>;
}

function renderList(props = {}, { initialEntry = "/runs/live" } = {}) {
  function Wrapper({ children }) {
    return (
      <MemoryRouter initialEntries={[initialEntry]}>
        <ThemeProvider theme={testTheme}>
          {children}
          <LocationSpy />
        </ThemeProvider>
      </MemoryRouter>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };

  return render(<LiveScenarioList {...props} />, { wrapper: Wrapper });
}

const MIXED_TRIALS = [
  {
    call_execution_id: "trial-passed",
    scenario_id: "scen-1",
    scenario_key: "billing-refund-eligible__t1",
    scenario_name: "Eligible refund request",
    persona_label: "Calm returning customer",
    trial_index: 1,
    critical: true,
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.PASSED,
    ended_reason: null,
    started_at: "2026-12-04T10:12:04.000Z",
    ended_at: "2026-12-04T10:13:10.000Z",
    turn_count: 6,
  },
  {
    call_execution_id: "trial-failed",
    scenario_id: "scen-2",
    scenario_key: "expired-promo-code__t1",
    scenario_name: "Expired promo code refusal",
    persona_label: "Impatient buyer",
    trial_index: 1,
    critical: false,
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.FAILED,
    ended_reason: {
      code: "policy_violation",
      domain: LIVE_FAILURE_DOMAIN.AGENT,
      text: "Applied an expired coupon after refusal policy triggered",
    },
    started_at: "2026-12-04T10:13:12.000Z",
    ended_at: "2026-12-04T10:14:20.000Z",
    turn_count: 8,
  },
  {
    call_execution_id: "trial-unmeasured",
    scenario_id: "scen-3",
    scenario_key: "missing-state-snapshot__t2",
    scenario_name: "Loyalty points balance inquiry",
    persona_label: "Frequent traveler",
    trial_index: 2,
    critical: false,
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.UNMEASURED,
    ended_reason: {
      code: "grader_unavailable",
      domain: LIVE_FAILURE_DOMAIN.GRADING,
      text: "Not scored — grading service timed out",
    },
    started_at: "2026-12-04T10:13:40.000Z",
    ended_at: "2026-12-04T10:14:40.000Z",
    turn_count: 5,
  },
  {
    call_execution_id: "trial-running",
    scenario_id: "scen-4",
    scenario_key: "cancel-subscription__t1",
    scenario_name: "Cancel annual subscription",
    persona_label: "Detail-oriented subscriber",
    trial_index: 1,
    critical: true,
    state: LIVE_TRIAL_STATE.RUNNING,
    verdict: null,
    ended_reason: null,
    started_at: "2026-12-04T10:14:45.000Z",
    ended_at: null,
    turn_count: 3,
  },
  {
    call_execution_id: "trial-grading",
    scenario_id: "scen-5",
    scenario_key: "downgrade-plan__t1",
    scenario_name: "Downgrade monthly plan",
    persona_label: "Budget-conscious caller",
    trial_index: 1,
    critical: false,
    state: LIVE_TRIAL_STATE.GRADING,
    verdict: null,
    ended_reason: null,
    started_at: "2026-12-04T10:14:00.000Z",
    ended_at: null,
    turn_count: 7,
  },
  {
    call_execution_id: "trial-interrupted",
    scenario_id: "scen-6",
    scenario_key: "expedited-shipping__t1",
    scenario_name: "Expedited shipping escalation",
    persona_label: "Urgent enterprise buyer",
    trial_index: 1,
    critical: false,
    state: LIVE_TRIAL_STATE.INTERRUPTED,
    verdict: null,
    ended_reason: {
      code: "provider_rate_limited",
      domain: LIVE_FAILURE_DOMAIN.CONNECTIVITY,
      text: "Interrupted — voice provider paused the call",
    },
    started_at: "2026-12-04T10:14:10.000Z",
    ended_at: "2026-12-04T10:14:35.000Z",
    turn_count: 1,
  },
  {
    call_execution_id: "trial-infra-not-started",
    scenario_id: "scen-7",
    scenario_key: "warranty-replacement__t2",
    scenario_name: "Warranty replacement claim",
    persona_label: "Frustrated buyer",
    trial_index: 2,
    critical: true,
    state: LIVE_TRIAL_STATE.NOT_STARTED,
    verdict: null,
    ended_reason: {
      code: "agent_not_ready_in_time",
      domain: LIVE_FAILURE_DOMAIN.ENVIRONMENT,
      text: "Didn\u2019t start \u2014 the environment wasn\u2019t ready",
    },
    started_at: null,
    ended_at: null,
    turn_count: 0,
  },
  {
    call_execution_id: "trial-queued",
    scenario_id: "scen-8",
    scenario_key: "address-change__t1",
    scenario_name: "Update shipping address",
    persona_label: "First-time caller",
    trial_index: 1,
    critical: false,
    state: LIVE_TRIAL_STATE.QUEUED,
    verdict: null,
    ended_reason: null,
    started_at: null,
    ended_at: null,
    turn_count: 0,
  },
];

function buildLargeTrialList(count) {
  return Array.from({ length: count }, (_, index) => ({
    call_execution_id: `large-trial-${index}`,
    scenario_id: `large-scen-${index}`,
    scenario_key: `scenario-${index}__t1`,
    scenario_name: `Scenario ${index + 1}`,
    persona_label: `Persona ${index + 1}`,
    trial_index: 1,
    critical: index % 10 === 0,
    state:
      index === 0
        ? LIVE_TRIAL_STATE.RUNNING
        : index % 2 === 0
          ? LIVE_TRIAL_STATE.DONE
          : LIVE_TRIAL_STATE.QUEUED,
    verdict: index > 0 && index % 2 === 0 ? LIVE_TRIAL_VERDICT.PASSED : null,
    ended_reason: null,
    started_at: "2026-12-04T10:12:00.000Z",
    ended_at: index > 0 && index % 2 === 0 ? "2026-12-04T10:13:00.000Z" : null,
    turn_count: index === 0 ? 2 : 4,
  }));
}

describe("LiveScenarioList", () => {
  describe("state vs verdict separation and row metadata", () => {
    it("renders scenario name, persona, trial index, critical marker, execution state, and separate verdict", () => {
      renderList({ trials: MIXED_TRIALS });

      expect(screen.getByText("Scenarios (8)")).toBeInTheDocument();

      const passedRow = screen.getByTestId("live-scenario-row-trial-passed");
      expect(passedRow).toHaveAttribute("data-trial-state", "done");
      expect(passedRow).toHaveAttribute("data-trial-verdict", "passed");
      expect(
        within(passedRow).getByText("Eligible refund request"),
      ).toBeInTheDocument();
      expect(
        within(passedRow).getByText(
          "Calm returning customer · Trial 1 · 6 turns",
        ),
      ).toBeInTheDocument();
      expect(
        within(passedRow).getByTestId("trial-critical-marker"),
      ).toHaveTextContent("Critical");
      expect(
        within(passedRow).getByTestId("trial-execution-state"),
      ).toHaveTextContent("Done");
      expect(within(passedRow).getByTestId("trial-verdict")).toHaveTextContent(
        "Passed",
      );

      const failedRow = screen.getByTestId("live-scenario-row-trial-failed");
      expect(
        within(failedRow).getByTestId("trial-execution-state"),
      ).toHaveTextContent("Done");
      expect(within(failedRow).getByTestId("trial-verdict")).toHaveTextContent(
        "Failed",
      );
      expect(
        within(failedRow).getByTestId("trial-ended-reason-container"),
      ).toHaveAttribute("data-non-agent-reason", "false");
      expect(
        within(failedRow).getByTestId("trial-ended-reason"),
      ).toHaveTextContent(
        "Applied an expired coupon after refusal policy triggered",
      );

      const unmeasuredRow = screen.getByTestId(
        "live-scenario-row-trial-unmeasured",
      );
      expect(
        within(unmeasuredRow).getByTestId("trial-execution-state"),
      ).toHaveTextContent("Done");
      expect(
        within(unmeasuredRow).getByTestId("trial-verdict"),
      ).toHaveTextContent("Not scored");
      expect(
        within(unmeasuredRow).queryByText("Failed"),
      ).not.toBeInTheDocument();

      for (const [id, expectedStateLabel] of [
        ["trial-running", "Running"],
        ["trial-grading", "Grading"],
        ["trial-interrupted", "Interrupted"],
        ["trial-infra-not-started", "Not started"],
        ["trial-queued", "Queued"],
      ]) {
        const row = screen.getByTestId(`live-scenario-row-${id}`);
        expect(
          within(row).getByTestId("trial-execution-state"),
        ).toHaveTextContent(expectedStateLabel);
        expect(
          within(row).queryByTestId("trial-verdict"),
        ).not.toBeInTheDocument();
      }
    });

    it("renders the contract snapshotRunning fixture accurately", () => {
      const fixtureTrials = LIVE_VIEW_FIXTURES.snapshotRunning.trials;
      renderList({
        trials: fixtureTrials,
        totalCount: LIVE_VIEW_FIXTURES.snapshotRunning.run.counts.total,
      });

      expect(screen.getByText("Scenarios (4)")).toBeInTheDocument();
      expect(
        screen.getByTestId(
          `live-scenario-row-${fixtureTrials[2].call_execution_id}`,
        ),
      ).toHaveAttribute("aria-current", "true");
    });

    it("renders Trial N · attempt M only when attempt_number > 1 and keeps Trial N otherwise", () => {
      renderList({
        trials: [
          {
            call_execution_id: "trial-attempt-2",
            scenario_key: "refund_retried__t1",
            scenario_name: "Retried refund scenario",
            persona_label: "Calm returning customer",
            trial_index: 1,
            attempt_number: 2,
            critical: false,
            state: LIVE_TRIAL_STATE.RUNNING,
            verdict: null,
            ended_reason: null,
            turn_count: 3,
          },
          {
            call_execution_id: "trial-attempt-1",
            scenario_key: "refund_first__t1",
            scenario_name: "First attempt scenario",
            persona_label: "Calm returning customer",
            trial_index: 1,
            attempt_number: 1,
            critical: false,
            state: LIVE_TRIAL_STATE.DONE,
            verdict: LIVE_TRIAL_VERDICT.PASSED,
            ended_reason: null,
            turn_count: 4,
          },
          {
            call_execution_id: "trial-attempt-missing",
            scenario_key: "refund_legacy__t2",
            scenario_name: "Legacy scenario without attempt",
            persona_label: "First-time buyer",
            trial_index: 2,
            critical: false,
            state: LIVE_TRIAL_STATE.QUEUED,
            verdict: null,
            ended_reason: null,
            turn_count: 0,
          },
        ],
      });

      expect(
        within(
          screen.getByTestId("live-scenario-row-trial-attempt-2"),
        ).getByText("Calm returning customer · Trial 1 · attempt 2 · 3 turns"),
      ).toBeInTheDocument();
      expect(
        within(
          screen.getByTestId("live-scenario-row-trial-attempt-1"),
        ).getByText("Calm returning customer · Trial 1 · 4 turns"),
      ).toBeInTheDocument();
      expect(
        within(
          screen.getByTestId("live-scenario-row-trial-attempt-missing"),
        ).getByText("First-time buyer · Trial 2"),
      ).toBeInTheDocument();
    });
  });

  describe("T16: infrastructure and non-agent failure honesty", () => {
    it("renders plain-English ended_reason text for infra failure without marking it as an agent failure", () => {
      renderList({ trials: MIXED_TRIALS });

      const infraRow = screen.getByTestId(
        "live-scenario-row-trial-infra-not-started",
      );
      expect(infraRow).toHaveAttribute("data-trial-state", "not_started");
      expect(infraRow).toHaveAttribute("data-trial-verdict", "");
      expect(
        within(infraRow).getByTestId("trial-execution-state"),
      ).toHaveTextContent("Not started");
      expect(
        within(infraRow).queryByTestId("trial-verdict"),
      ).not.toBeInTheDocument();
      expect(within(infraRow).queryByText("Failed")).not.toBeInTheDocument();
      expect(
        within(infraRow).getByTestId("trial-ended-reason-container"),
      ).toHaveAttribute("data-non-agent-reason", "true");
      expect(
        within(infraRow).getByTestId("trial-ended-reason"),
      ).toHaveTextContent(
        "Didn\u2019t start \u2014 the environment wasn\u2019t ready",
      );

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.FAILED}`,
        ),
      );
      expect(
        screen.queryByTestId("live-scenario-row-trial-infra-not-started"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByTestId("live-scenario-row-trial-failed"),
      ).toBeInTheDocument();

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.NOT_STARTED}`,
        ),
      );
      expect(
        screen.getByTestId("live-scenario-row-trial-infra-not-started"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("live-scenario-row-trial-interrupted"),
      ).not.toBeInTheDocument();

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.INTERRUPTED}`,
        ),
      );
      expect(
        screen.getByTestId("live-scenario-row-trial-interrupted"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("live-scenario-row-trial-infra-not-started"),
      ).not.toBeInTheDocument();
    });

    it("trusts the server verdict verbatim so list counts stay aligned with run header counts while keeping non-agent styling on ended_reason", () => {
      const serverDecidedTrial = {
        call_execution_id: "trial-server-verdict",
        scenario_key: "server-verdict__t1",
        scenario_name: "Order lookup during transient warning",
        persona_label: "Regular caller",
        trial_index: 1,
        critical: false,
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.FAILED,
        ended_reason: {
          code: "world_unavailable",
          domain: LIVE_FAILURE_DOMAIN.ENVIRONMENT,
          text: "Didnt start — the environment wasnt ready",
        },
        turn_count: 1,
      };

      expect(resolveLiveTrialVerdict(serverDecidedTrial)).toBe(
        LIVE_TRIAL_VERDICT.FAILED,
      );

      renderList({ trials: [serverDecidedTrial] });
      const row = screen.getByTestId("live-scenario-row-trial-server-verdict");
      expect(within(row).getByTestId("trial-verdict")).toHaveTextContent(
        "Failed",
      );
      expect(
        within(row).getByTestId("trial-ended-reason-container"),
      ).toHaveAttribute("data-non-agent-reason", "true");
    });
  });

  describe("filters, search, and hidden selected trial hint", () => {
    it("displays accurate counts for all eight filters including separate Interrupted and Not started chips", () => {
      renderList({ trials: MIXED_TRIALS });

      expect(
        screen.getByTestId(`live-scenario-filter-${LIVE_SCENARIO_FILTER.ALL}`),
      ).toHaveTextContent("All8");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.RUNNING}`,
        ),
      ).toHaveTextContent("Running2");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.PASSED}`,
        ),
      ).toHaveTextContent("Passed1");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.FAILED}`,
        ),
      ).toHaveTextContent("Failed1");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.NOT_SCORED}`,
        ),
      ).toHaveTextContent("Not scored1");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.INTERRUPTED}`,
        ),
      ).toHaveTextContent("Interrupted1");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.NOT_STARTED}`,
        ),
      ).toHaveTextContent("Not started1");
      expect(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.CRITICAL}`,
        ),
      ).toHaveTextContent("Critical3");

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.RUNNING}`,
        ),
      );
      expect(screen.getAllByRole("listitem")).toHaveLength(2);
      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toBeInTheDocument();
      expect(
        screen.getByTestId("live-scenario-row-trial-grading"),
      ).toBeInTheDocument();

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.CRITICAL}`,
        ),
      );
      expect(screen.getAllByRole("listitem")).toHaveLength(3);
    });

    it("shows a hint when filters hide the selected trial and restores it on Show click", () => {
      renderList({ trials: MIXED_TRIALS });

      expect(
        screen.queryByTestId("selected-trial-hidden-hint"),
      ).not.toBeInTheDocument();

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.FAILED}`,
        ),
      );

      const hint = screen.getByTestId("selected-trial-hidden-hint");
      expect(hint).toHaveTextContent(
        LIVE_SCENARIO_COPY.selectedTrialHiddenHint,
      );

      fireEvent.click(
        within(hint).getByRole("button", {
          name: LIVE_SCENARIO_COPY.showHiddenTrialLabel,
        }),
      );

      expect(
        screen.queryByTestId("selected-trial-hidden-hint"),
      ).not.toBeInTheDocument();
      expect(screen.getAllByRole("listitem")).toHaveLength(8);
      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toHaveAttribute("aria-current", "true");
    });

    it("searches by scenario name, persona label, and ended_reason text, with reset on empty match", async () => {
      renderList({ trials: MIXED_TRIALS });

      const searchInput = screen.getByLabelText(
        LIVE_SCENARIO_COPY.searchAriaLabel,
      );

      fireEvent.change(searchInput, { target: { value: "environment wasn" } });
      // The list waits for the typing to settle.
      expect(screen.getAllByRole("listitem")).toHaveLength(8);
      await waitFor(() =>
        expect(screen.getAllByRole("listitem")).toHaveLength(1),
      );
      expect(
        screen.getByTestId("live-scenario-row-trial-infra-not-started"),
      ).toBeInTheDocument();

      fireEvent.change(searchInput, { target: { value: "impatient buyer" } });
      expect(
        await screen.findByTestId("live-scenario-row-trial-failed"),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("listitem")).toHaveLength(1);

      fireEvent.change(searchInput, { target: { value: "no-match-xyz" } });
      expect(
        await screen.findByText(LIVE_SCENARIO_COPY.emptyFilterTitle),
      ).toBeInTheDocument();

      fireEvent.click(
        screen.getByRole("button", {
          name: LIVE_SCENARIO_COPY.resetFiltersLabel,
        }),
      );
      expect(screen.getAllByRole("listitem")).toHaveLength(8);
      expect(searchInput).toHaveValue("");
    });

    it("stays cleared when filters are reset before the typing settled", async () => {
      renderList({ trials: MIXED_TRIALS });
      const user = userEvent.setup();
      const searchInput = screen.getByLabelText(
        LIVE_SCENARIO_COPY.searchAriaLabel,
      );
      await user.type(searchInput, "no-match-xyz{Enter}");
      await user.type(searchInput, "z");
      await user.click(
        screen.getByRole("button", {
          name: LIVE_SCENARIO_COPY.resetFiltersLabel,
        }),
      );
      expect(searchInput).toHaveValue("");
      await new Promise((resolve) => {
        setTimeout(resolve, 350);
      });
      expect(searchInput).toHaveValue("");
      expect(screen.getAllByRole("listitem")).toHaveLength(8);
    });
  });

  describe("URL ?trial= pinning, auto-follow, missing-trial notice, and Back to the running call", () => {
    it("auto-follows the running trial by default, pins clicked trials in ?trial=, and snaps back via Back to the running call", () => {
      renderList({ trials: MIXED_TRIALS });

      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toHaveAttribute("aria-current", "true");
      expect(
        screen.getByText(LIVE_SCENARIO_COPY.followingLiveLabel),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: LIVE_SCENARIO_COPY.backToRunningLabel,
        }),
      ).not.toBeInTheDocument();

      fireEvent.click(screen.getByTestId("live-scenario-row-trial-passed"));

      expect(
        screen.getByTestId("live-scenario-row-trial-passed"),
      ).toHaveAttribute("aria-current", "true");
      expect(screen.getByTestId("router-search")).toHaveTextContent(
        `?${LIVE_TRIAL_QUERY_PARAM}=trial-passed`,
      );
      expect(
        screen.getByText(LIVE_SCENARIO_COPY.pinnedLabel),
      ).toBeInTheDocument();

      const returnBanner = screen.getByTestId("back-to-running-banner");
      expect(
        within(returnBanner).getByText(
          "Running now: Cancel annual subscription",
        ),
      ).toBeInTheDocument();
      const returnButton = within(returnBanner).getByRole("button", {
        name: LIVE_SCENARIO_COPY.backToRunningLabel,
      });

      fireEvent.click(returnButton);

      expect(screen.getByTestId("router-search")).toHaveTextContent("");
      expect(
        screen.queryByTestId("back-to-running-banner"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toHaveAttribute("aria-current", "true");
    });

    it("shows Trial not found in this run and drops an invalid ?trial= param once trials load", () => {
      renderList(
        { trials: MIXED_TRIALS },
        {
          initialEntry: `/runs/live?tab=live&${LIVE_TRIAL_QUERY_PARAM}=does-not-exist`,
        },
      );

      const notice = screen.getByTestId("trial-not-found-notice");
      expect(notice).toHaveTextContent(LIVE_SCENARIO_COPY.trialNotFoundNotice);
      expect(screen.getByTestId("router-search")).toHaveTextContent(
        "?tab=live",
      );
      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toHaveAttribute("aria-current", "true");

      fireEvent.click(within(notice).getByRole("button", { name: /close/i }));
      expect(
        screen.queryByTestId("trial-not-found-notice"),
      ).not.toBeInTheDocument();
    });

    it("clears hiding filters when returning to the running call so the active row is visible", () => {
      renderList(
        { trials: MIXED_TRIALS },
        { initialEntry: `/runs/live?${LIVE_TRIAL_QUERY_PARAM}=trial-passed` },
      );

      fireEvent.click(
        screen.getByTestId(
          `live-scenario-filter-${LIVE_SCENARIO_FILTER.PASSED}`,
        ),
      );
      expect(screen.getAllByRole("listitem")).toHaveLength(1);
      expect(
        screen.queryByTestId("live-scenario-row-trial-running"),
      ).not.toBeInTheDocument();

      fireEvent.click(
        screen.getByRole("button", {
          name: LIVE_SCENARIO_COPY.backToRunningLabel,
        }),
      );

      expect(screen.getAllByRole("listitem")).toHaveLength(8);
      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toHaveAttribute("aria-current", "true");
    });

    it("supports controlled selection props for parent LiveRunView integration", () => {
      const handleSelectTrial = vi.fn();
      const handleReturnToRunning = vi.fn();

      renderList({
        trials: MIXED_TRIALS,
        selectedTrialId: "trial-passed",
        isPinned: true,
        canReturnToRunning: true,
        runningTrial: MIXED_TRIALS[3],
        onSelectTrial: handleSelectTrial,
        onReturnToRunning: handleReturnToRunning,
      });

      fireEvent.click(screen.getByTestId("live-scenario-row-trial-failed"));
      expect(handleSelectTrial).toHaveBeenCalledWith(
        "trial-failed",
        MIXED_TRIALS[1],
      );
      expect(screen.getByTestId("router-search")).toHaveTextContent("");

      fireEvent.click(
        screen.getByRole("button", {
          name: LIVE_SCENARIO_COPY.backToRunningLabel,
        }),
      );
      expect(handleReturnToRunning).toHaveBeenCalledTimes(1);
    });

    it("auto-follows a newly running trial when unpinned and stays on the pinned trial when ?trial= is set", () => {
      const { rerender } = renderList({ trials: MIXED_TRIALS });

      expect(
        screen.getByTestId("live-scenario-row-trial-running"),
      ).toHaveAttribute("aria-current", "true");

      const nextTrials = MIXED_TRIALS.map((trial) => {
        if (trial.call_execution_id === "trial-running") {
          return {
            ...trial,
            state: LIVE_TRIAL_STATE.DONE,
            verdict: LIVE_TRIAL_VERDICT.PASSED,
          };
        }
        if (trial.call_execution_id === "trial-queued") {
          return {
            ...trial,
            state: LIVE_TRIAL_STATE.RUNNING,
            turn_count: 1,
          };
        }
        return trial;
      });

      rerender(<LiveScenarioList trials={nextTrials} />);
      expect(
        screen.getByTestId("live-scenario-row-trial-queued"),
      ).toHaveAttribute("aria-current", "true");

      fireEvent.click(screen.getByTestId("live-scenario-row-trial-failed"));
      expect(
        screen.getByTestId("live-scenario-row-trial-failed"),
      ).toHaveAttribute("aria-current", "true");

      const laterTrials = nextTrials.map((trial) =>
        trial.call_execution_id === "trial-queued"
          ? { ...trial, turn_count: 4 }
          : trial,
      );
      rerender(<LiveScenarioList trials={laterTrials} />);
      expect(
        screen.getByTestId("live-scenario-row-trial-failed"),
      ).toHaveAttribute("aria-current", "true");
    });

    it("renders loading skeletons and empty state cleanly", () => {
      const { rerender } = renderList({ trials: [], loading: true });
      expect(
        screen.getByTestId("live-scenario-list-loading"),
      ).toBeInTheDocument();

      rerender(<LiveScenarioList trials={[]} loading={false} />);
      expect(
        screen.getByText(LIVE_SCENARIO_COPY.emptyRunTitle),
      ).toBeInTheDocument();
    });
  });

  describe("virtualization and memoization at 500-trial scale", () => {
    it("virtualizes a 500-trial run and avoids re-rendering unaffected memoized rows on live turn updates", () => {
      const largeTrials = buildLargeTrialList(500);
      const rowRenderSpy = vi.spyOn(
        scenarioListConstants,
        "isNonAgentEndedReason",
      );

      const { rerender } = renderList({ trials: largeTrials });

      expect(screen.getByText("Scenarios (500)")).toBeInTheDocument();
      const renderedRows = screen.getAllByRole("listitem");
      expect(renderedRows.length).toBeGreaterThan(0);
      expect(renderedRows.length).toBeLessThan(40);
      expect(
        screen.getByTestId("live-scenario-row-large-trial-0"),
      ).toHaveTextContent("2 turns");
      expect(rowRenderSpy.mock.calls.length).toBeGreaterThan(0);

      rowRenderSpy.mockClear();

      const updatedTrials = [
        { ...largeTrials[0], turn_count: 3 },
        ...largeTrials.slice(1),
      ];
      rerender(<LiveScenarioList trials={updatedTrials} />);

      expect(
        screen.getByTestId("live-scenario-row-large-trial-0"),
      ).toHaveTextContent("3 turns");
      expect(rowRenderSpy).toHaveBeenCalledTimes(1);
      rowRenderSpy.mockRestore();
    });
  });
});
