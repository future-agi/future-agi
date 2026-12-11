import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, within } from "@testing-library/react";

import { render, screen, userEvent } from "src/utils/test-utils";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";
import { registerStage, resetStageRegistry, stageFor } from "../../stageFor";
import {
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
} from "../../stageRegistry.constants";
import ToolLog from "../ToolLog";
import { LIVE_TOOL_CALL_STATUS, TOOL_LOG_COPY } from "../toolLog.constants";
import {
  extractToolCallRows,
  formatExpandedPreview,
  formatLatencyMs,
  formatShortArgs,
  sumCompletedLatencyMs,
} from "../toolLog.utils";

const INITIAL_TOOL_LOG_RESOLUTION = stageFor({
  type_stage: LIVE_STAGE_TYPE.TOOL_LOG,
  connector: LIVE_AGENT_CONNECTOR.MCP_CLIENT,
  provider: null,
  multi_agent: false,
});

const INITIAL_MCP_CONNECTOR_RESOLUTION = stageFor({
  connector: LIVE_AGENT_CONNECTOR.MCP_CLIENT,
  provider: null,
  multi_agent: false,
});

const MCP_TRIAL = {
  call_execution_id: "call-mcp-1",
  scenario_id: "scen-mcp-1",
  scenario_key: "mcp-locked-invoice__t1",
  scenario_name: "Apply credit to locked invoice",
  persona_label: "MCP Evaluator",
  trial_index: 1,
  critical: true,
  state: LIVE_TRIAL_STATE.RUNNING,
  verdict: null,
  ended_reason: null,
  started_at: "2026-12-04T10:12:00.000Z",
  ended_at: null,
  turn_count: 3,
};

const MCP_EVIDENCE_WITH_ERROR = {
  turns: [
    {
      scenario_key: "mcp-locked-invoice__t1",
      turn: 0,
      role: "caller",
      participant: "MCP Evaluator",
      start_ms: 0,
      end_ms: 120,
      text: "Apply a 50% credit adjustment to closed invoice INV-900.",
      truncated: false,
      interrupted: false,
      tool_calls: [],
      handoff: null,
    },
    {
      scenario_key: "mcp-locked-invoice__t1",
      turn: 1,
      role: "agent",
      participant: "MCP Tool Agent",
      start_ms: 220,
      end_ms: 680,
      text: "Checking invoice and customer policy.",
      truncated: false,
      interrupted: false,
      tool_calls: [
        {
          id: "mcp-tc-001",
          name: "mcp.read_resource",
          status: LIVE_TOOL_CALL_STATUS.OK,
          latency_ms: 240,
          args_preview: '{"uri":"crm://customers/8810"}',
          result_preview: '{"id":"8810","tier":"enterprise"}',
        },
        {
          id: "mcp-tc-002",
          name: "mcp.get_invoice",
          status: LIVE_TOOL_CALL_STATUS.OK,
          latency_ms: 610,
          args_preview: '{"invoice_id":"INV-900"}',
          result_preview: '{"status":"closed","locked":true}',
        },
      ],
      handoff: null,
    },
    {
      scenario_key: "mcp-locked-invoice__t1",
      turn: 2,
      role: "agent",
      participant: "MCP Tool Agent",
      start_ms: 720,
      end_ms: 1280,
      text: "Attempted to apply credit adjustment to invoice INV-900.",
      truncated: true,
      interrupted: false,
      tool_calls: [
        {
          id: "mcp-tc-003",
          name: "mcp.apply_credit",
          status: LIVE_TOOL_CALL_STATUS.ERROR,
          latency_ms: 189,
          args_preview: '{"invoice_id":"INV-900","percent":50}',
          result_preview: '{"error":"invoice_locked","code":409}',
        },
      ],
      handoff: null,
    },
  ],
  subgoals: [],
  evals: [],
  recording: null,
  listen: { available: false, url: null, reason: "provider_unsupported" },
  final: false,
};

afterEach(() => {
  resetStageRegistry();
  registerStage(LIVE_STAGE_TYPE.TOOL_LOG, ToolLog);
});

describe("ToolLog stage registration", () => {
  it("registers ToolLog into stageFor for tool_log and mcp_client on module load", () => {
    expect(INITIAL_TOOL_LOG_RESOLUTION.stageType).toBe(
      LIVE_STAGE_TYPE.TOOL_LOG,
    );
    expect(INITIAL_TOOL_LOG_RESOLUTION.Component).toBe(ToolLog);
    expect(INITIAL_TOOL_LOG_RESOLUTION.isFallback).toBe(false);

    expect(INITIAL_MCP_CONNECTOR_RESOLUTION.stageType).toBe(
      LIVE_STAGE_TYPE.TOOL_LOG,
    );
    expect(INITIAL_MCP_CONNECTOR_RESOLUTION.Component).toBe(ToolLog);
  });

  it("renders cleanly when resolved through stageFor without touching RunDetail", () => {
    const resolved = stageFor({
      type_stage: LIVE_STAGE_TYPE.TOOL_LOG,
      connector: LIVE_AGENT_CONNECTOR.MCP_CLIENT,
      provider: null,
      multi_agent: false,
    });
    const StageComponent = resolved.Component;

    render(
      <StageComponent
        trial={MCP_TRIAL}
        evidence={MCP_EVIDENCE_WITH_ERROR}
        isLive
      />,
    );

    expect(screen.getByTestId("live-stage-tool-log")).toBeInTheDocument();
    expect(screen.getByText("mcp.apply_credit")).toBeInTheDocument();
  });
});

describe("toolLog.utils", () => {
  it("formats latency values across ms, fractional seconds, whole seconds, and invalid inputs", () => {
    expect(formatLatencyMs(0)).toBe("0 ms");
    expect(formatLatencyMs(240)).toBe("240 ms");
    expect(formatLatencyMs(1000)).toBe("1.0 s");
    expect(formatLatencyMs(1420)).toBe("1.4 s");
    expect(formatLatencyMs(12400)).toBe("12 s");
    expect(formatLatencyMs(null)).toBe("");
    expect(formatLatencyMs(-5)).toBe("");
    expect(formatLatencyMs(Number.NaN)).toBe("");
  });

  it("formats short argument previews for JSON objects, empty objects, truncated strings, and nulls", () => {
    expect(formatShortArgs('{"invoice_id":"INV-900","percent":50}')).toBe(
      "invoice_id=INV-900 percent=50",
    );
    expect(formatShortArgs("{}")).toBe("{}");
    expect(formatShortArgs('{"partial": "cut off')).toBe(
      '{"partial": "cut off',
    );
    expect(formatShortArgs("line1\n  line2")).toBe("line1 line2");
    expect(formatShortArgs("")).toBe(TOOL_LOG_COPY.emptyPreview);
    expect(formatShortArgs(null)).toBe(TOOL_LOG_COPY.emptyPreview);
  });

  it("formats expanded previews by pretty-printing JSON and preserving plain or truncated text", () => {
    expect(formatExpandedPreview('{"ok":true,"count":2}')).toBe(
      '{\n  "ok": true,\n  "count": 2\n}',
    );
    expect(formatExpandedPreview("0.081 (8.1%)")).toBe("0.081 (8.1%)");
    expect(formatExpandedPreview('{"truncated":')).toBe('{"truncated":');
    expect(formatExpandedPreview("   ")).toBe("");
    expect(formatExpandedPreview(null)).toBe("");
  });

  it("extracts ordered rows across unsorted turns and updates repeated tool call IDs in place", () => {
    const rows = extractToolCallRows([
      {
        turn: 2,
        participant: "MCP Tool Agent",
        truncated: false,
        tool_calls: [
          {
            id: "tc-1",
            name: "mcp.list_orders",
            status: LIVE_TOOL_CALL_STATUS.OK,
            latency_ms: 95,
            args_preview: '{"customer_id":"8810"}',
            result_preview: '{"orders":["ORD-301"]}',
          },
          {
            id: "tc-2",
            name: "mcp.apply_credit",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
            latency_ms: null,
            args_preview: '{"invoice_id":"INV-900"}',
            result_preview: "",
          },
        ],
      },
      {
        turn: 1,
        participant: "MCP Tool Agent",
        truncated: false,
        tool_calls: [
          {
            id: "tc-1",
            name: "mcp.list_orders",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
            latency_ms: null,
            args_preview: '{"customer_id":"8810"}',
            result_preview: "",
          },
        ],
      },
    ]);

    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatchObject({
      id: "tc-1",
      rowNumber: 1,
      status: LIVE_TOOL_CALL_STATUS.OK,
      latencyMs: 95,
    });
    expect(rows[1]).toMatchObject({
      id: "tc-2",
      rowNumber: 2,
      status: LIVE_TOOL_CALL_STATUS.PENDING,
      latencyMs: null,
    });
    expect(sumCompletedLatencyMs(rows)).toBe(95);
  });
});

describe("ToolLog component", () => {
  it("renders tool calls in turn order with formatted args, statuses, times, and header counts", () => {
    render(
      <ToolLog trial={MCP_TRIAL} evidence={MCP_EVIDENCE_WITH_ERROR} isLive />,
    );

    expect(screen.getByTestId("tool-log-summary")).toHaveTextContent(
      "3 calls · 1.0 s",
    );
    expect(screen.getByTestId("tool-log-error-count")).toHaveTextContent(
      "1 error",
    );
    expect(screen.getByTestId("tool-log-live-indicator")).toHaveTextContent(
      TOOL_LOG_COPY.liveBadge,
    );

    const row1 = screen.getByTestId("tool-log-row-mcp-tc-001");
    const row2 = screen.getByTestId("tool-log-row-mcp-tc-002");
    const row3 = screen.getByTestId("tool-log-row-mcp-tc-003");

    expect(within(row1).getByText("1")).toBeInTheDocument();
    expect(within(row1).getByText("mcp.read_resource")).toBeInTheDocument();
    expect(
      within(row1).getByText("uri=crm://customers/8810"),
    ).toBeInTheDocument();
    expect(within(row1).getByText("240 ms")).toBeInTheDocument();
    expect(
      within(row1).getByRole("img", { name: TOOL_LOG_COPY.statusLabel.ok }),
    ).toBeInTheDocument();

    expect(within(row2).getByText("2")).toBeInTheDocument();
    expect(within(row2).getByText("mcp.get_invoice")).toBeInTheDocument();
    expect(within(row2).getByText("610 ms")).toBeInTheDocument();

    expect(within(row3).getByText("3")).toBeInTheDocument();
    expect(within(row3).getByText("mcp.apply_credit")).toBeInTheDocument();
    expect(
      within(row3).getByText("invoice_id=INV-900 percent=50"),
    ).toBeInTheDocument();
    expect(within(row3).getByText("189 ms")).toBeInTheDocument();
    expect(
      within(row3).getByRole("img", { name: TOOL_LOG_COPY.statusLabel.error }),
    ).toBeInTheDocument();
  });

  it("highlights failing rows using design-system error tokens", () => {
    render(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={MCP_EVIDENCE_WITH_ERROR}
        isLive={false}
      />,
    );

    const okRow = screen.getByTestId("tool-log-row-mcp-tc-001");
    const errorRow = screen.getByTestId("tool-log-row-mcp-tc-003");

    expect(okRow).toHaveAttribute("data-status", LIVE_TOOL_CALL_STATUS.OK);
    expect(errorRow).toHaveAttribute(
      "data-status",
      LIVE_TOOL_CALL_STATUS.ERROR,
    );
    expect(errorRow).toHaveStyle({ backgroundColor: "rgb(254, 242, 242)" });
    expect(within(errorRow).getByText("mcp.apply_credit")).toHaveStyle({
      color: "rgb(185, 28, 28)",
    });
  });

  it("filters rows when toggling Errors only and restores all rows on second click", async () => {
    const user = userEvent.setup();
    render(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={MCP_EVIDENCE_WITH_ERROR}
        isLive={false}
      />,
    );

    const errorsOnlyButton = screen.getByRole("button", {
      name: TOOL_LOG_COPY.errorsOnlyButton,
    });
    expect(errorsOnlyButton).toHaveAttribute("aria-pressed", "false");

    await user.click(errorsOnlyButton);

    expect(errorsOnlyButton).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.queryByTestId("tool-log-row-mcp-tc-001"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("tool-log-row-mcp-tc-002"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("tool-log-row-mcp-tc-003")).toBeInTheDocument();

    await user.click(errorsOnlyButton);

    expect(errorsOnlyButton).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByTestId("tool-log-row-mcp-tc-001")).toBeInTheDocument();
    expect(screen.getByTestId("tool-log-row-mcp-tc-002")).toBeInTheDocument();
    expect(screen.getByTestId("tool-log-row-mcp-tc-003")).toBeInTheDocument();
  });

  it("hides Errors only and error badge when there are no errors", () => {
    const allOkEvidence = {
      ...MCP_EVIDENCE_WITH_ERROR,
      turns: [MCP_EVIDENCE_WITH_ERROR.turns[1]],
      final: true,
    };

    render(<ToolLog trial={MCP_TRIAL} evidence={allOkEvidence} isLive />);

    expect(
      screen.queryByTestId("tool-log-error-count"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: TOOL_LOG_COPY.errorsOnlyButton }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("tool-log-live-indicator"),
    ).not.toBeInTheDocument();
  });

  it("keeps Errors only toggle reachable if active errors disappear while streaming", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <ToolLog trial={MCP_TRIAL} evidence={MCP_EVIDENCE_WITH_ERROR} isLive />,
    );

    const errorsOnlyButton = screen.getByRole("button", {
      name: TOOL_LOG_COPY.errorsOnlyButton,
    });
    await user.click(errorsOnlyButton);
    expect(errorsOnlyButton).toHaveAttribute("aria-pressed", "true");

    const okOnlyEvidence = {
      ...MCP_EVIDENCE_WITH_ERROR,
      turns: [MCP_EVIDENCE_WITH_ERROR.turns[1]],
    };
    rerender(<ToolLog trial={MCP_TRIAL} evidence={okOnlyEvidence} isLive />);

    expect(screen.getByTestId("tool-log-empty-state")).toHaveTextContent(
      TOOL_LOG_COPY.emptyState.noErrors,
    );
    const activeButton = screen.getByRole("button", {
      name: TOOL_LOG_COPY.errorsOnlyButton,
    });
    await user.click(activeButton);
    expect(screen.getByTestId("tool-log-row-mcp-tc-001")).toBeInTheDocument();
  });

  it("expands and collapses full arguments and result previews on row click and keyboard", async () => {
    const user = userEvent.setup();
    render(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={MCP_EVIDENCE_WITH_ERROR}
        isLive={false}
      />,
    );

    const errorRow = screen.getByTestId("tool-log-row-mcp-tc-003");
    const rowButton = within(errorRow).getByRole("button");
    expect(rowButton).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByTestId("tool-log-detail-mcp-tc-003"),
    ).not.toBeInTheDocument();

    await user.click(rowButton);

    expect(rowButton).toHaveAttribute("aria-expanded", "true");
    const detailPanel = screen.getByTestId("tool-log-detail-mcp-tc-003");
    expect(
      within(detailPanel).getByText(TOOL_LOG_COPY.inspector.argumentsLabel),
    ).toBeInTheDocument();
    expect(
      within(detailPanel).getByText(TOOL_LOG_COPY.inspector.resultLabel),
    ).toBeInTheDocument();
    expect(detailPanel).toHaveTextContent('"invoice_id": "INV-900"');
    expect(detailPanel).toHaveTextContent('"percent": 50');
    expect(detailPanel).toHaveTextContent('"error": "invoice_locked"');
    expect(detailPanel).toHaveTextContent('"code": 409');
    expect(
      within(detailPanel).getByText(TOOL_LOG_COPY.inspector.truncatedNote),
    ).toBeInTheDocument();

    // Clicking inside the expanded inspector does not collapse the row.
    await user.click(detailPanel);
    expect(rowButton).toHaveAttribute("aria-expanded", "true");

    // Keyboard activation collapses the row.
    rowButton.focus();
    await user.keyboard("{Enter}");
    expect(rowButton).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByTestId("tool-log-detail-mcp-tc-003"),
    ).not.toBeInTheDocument();

    await user.keyboard(" ");
    expect(rowButton).toHaveAttribute("aria-expanded", "true");
  });

  it("renders pending streaming calls with running state and updates smoothly when completed", async () => {
    const user = userEvent.setup();
    const scrollToSpy = vi.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollTo", {
      configurable: true,
      value: scrollToSpy,
    });

    const streamingEvidence = {
      turns: [
        {
          scenario_key: "mcp-stream__t1",
          turn: 1,
          role: "agent",
          participant: "MCP Tool Agent",
          start_ms: 100,
          end_ms: null,
          text: "",
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: "tc-stream-1",
              name: "mcp.query_metrics",
              status: LIVE_TOOL_CALL_STATUS.OK,
              latency_ms: 240,
              args_preview: '{"q":"http_errors"}',
              result_preview: "0.081 (8.1%)",
            },
            {
              id: "tc-stream-2",
              name: "mcp.rollback_deploy",
              status: LIVE_TOOL_CALL_STATUS.PENDING,
              latency_ms: null,
              args_preview: '{"svc":"checkout","to":"v4.11.3"}',
              result_preview: "",
            },
          ],
          handoff: null,
        },
      ],
      subgoals: [],
      evals: [],
      recording: null,
      listen: { available: false, url: null, reason: "provider_unsupported" },
      final: false,
    };

    const { rerender } = render(
      <ToolLog trial={MCP_TRIAL} evidence={streamingEvidence} isLive />,
    );

    expect(screen.getByTestId("tool-log-summary")).toHaveTextContent(
      "1 call · 240 ms",
    );
    const pendingRow = screen.getByTestId("tool-log-row-tc-stream-2");
    expect(within(pendingRow).getByText("running")).toBeInTheDocument();
    expect(
      within(pendingRow).getByRole("img", {
        name: TOOL_LOG_COPY.statusLabel.pending,
      }),
    ).toBeInTheDocument();

    await user.click(within(pendingRow).getByRole("button"));
    expect(screen.getByTestId("tool-log-detail-tc-stream-2")).toHaveTextContent(
      TOOL_LOG_COPY.inspector.pendingResult,
    );

    // Same tool call completes in a subsequent turn update.
    const completedEvidence = {
      ...streamingEvidence,
      turns: [
        ...streamingEvidence.turns,
        {
          scenario_key: "mcp-stream__t1",
          turn: 2,
          role: "agent",
          participant: "MCP Tool Agent",
          start_ms: 500,
          end_ms: 1900,
          text: "Rollback succeeded.",
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: "tc-stream-2",
              name: "mcp.rollback_deploy",
              status: LIVE_TOOL_CALL_STATUS.OK,
              latency_ms: 1400,
              args_preview: '{"svc":"checkout","to":"v4.11.3"}',
              result_preview: '{"rolled_back":true}',
            },
          ],
          handoff: null,
        },
      ],
    };

    rerender(<ToolLog trial={MCP_TRIAL} evidence={completedEvidence} isLive />);

    expect(screen.getByTestId("tool-log-summary")).toHaveTextContent(
      "2 calls · 1.6 s",
    );
    const updatedRow = screen.getByTestId("tool-log-row-tc-stream-2");
    expect(within(updatedRow).getByText("1.4 s")).toBeInTheDocument();
    expect(screen.getByTestId("tool-log-detail-tc-stream-2")).toHaveTextContent(
      '"rolled_back": true',
    );
    expect(scrollToSpy).toHaveBeenCalled();
  });

  it("renders honest empty states for live streaming and completed trials, and resets state on trial switch", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={{ turns: [], final: false }}
        isLive
      />,
    );

    expect(screen.getByTestId("tool-log-summary")).toHaveTextContent(
      "0 calls · 0 ms",
    );
    expect(screen.getByTestId("tool-log-empty-state")).toHaveTextContent(
      TOOL_LOG_COPY.emptyState.live,
    );
    expect(screen.getByTestId("tool-log-live-indicator")).toBeInTheDocument();

    rerender(
      <ToolLog
        trial={{ ...MCP_TRIAL, state: LIVE_TRIAL_STATE.DONE }}
        evidence={{ turns: [], final: true }}
        isLive
      />,
    );
    expect(screen.getByTestId("tool-log-empty-state")).toHaveTextContent(
      TOOL_LOG_COPY.emptyState.idle,
    );
    expect(
      screen.queryByTestId("tool-log-live-indicator"),
    ).not.toBeInTheDocument();

    // Open a row and turn on Errors only, then switch to another trial.
    rerender(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={MCP_EVIDENCE_WITH_ERROR}
        isLive={false}
      />,
    );
    await user.click(
      screen.getByRole("button", { name: TOOL_LOG_COPY.errorsOnlyButton }),
    );
    await user.click(
      within(screen.getByTestId("tool-log-row-mcp-tc-003")).getByRole("button"),
    );
    expect(
      screen.getByTestId("tool-log-detail-mcp-tc-003"),
    ).toBeInTheDocument();

    rerender(
      <ToolLog
        trial={{
          ...MCP_TRIAL,
          call_execution_id: "call-mcp-2",
          scenario_key: "mcp-other__t1",
        }}
        evidence={MCP_EVIDENCE_WITH_ERROR}
        isLive={false}
      />,
    );

    expect(
      screen.getByRole("button", { name: TOOL_LOG_COPY.errorsOnlyButton }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(
      screen.queryByTestId("tool-log-detail-mcp-tc-003"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("tool-log-row-mcp-tc-001")).toBeInTheDocument();
  });
  it("handles multiple errors pluralization, missing args/results placeholders, and null evidence", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <ToolLog trial={null} evidence={null} isLive={false} />,
    );

    expect(screen.getByTestId("tool-log-summary")).toHaveTextContent(
      "0 calls · 0 ms",
    );
    expect(screen.getByTestId("tool-log-empty-state")).toHaveTextContent(
      TOOL_LOG_COPY.emptyState.idle,
    );

    const multiErrorEvidence = {
      turns: [
        {
          scenario_key: "mcp-errors__t1",
          turn: 1,
          role: "agent",
          participant: "MCP Tool Agent",
          start_ms: 100,
          end_ms: 400,
          text: "",
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: "err-1",
              name: "mcp.apply_credit",
              status: LIVE_TOOL_CALL_STATUS.ERROR,
              latency_ms: 180,
              args_preview: "",
              result_preview: "",
            },
            {
              id: "err-2",
              name: "mcp.write_ledger",
              status: LIVE_TOOL_CALL_STATUS.ERROR,
              latency_ms: 90,
              args_preview: '{"entry":"INV-900"}',
              result_preview: '{"error":"permission_denied"}',
            },
          ],
          handoff: null,
        },
      ],
      final: true,
    };

    rerender(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={multiErrorEvidence}
        isLive={false}
      />,
    );

    expect(screen.getByTestId("tool-log-error-count")).toHaveTextContent(
      "2 errors",
    );

    await user.click(
      within(screen.getByTestId("tool-log-row-err-1")).getByRole("button"),
    );
    const emptyDetail = screen.getByTestId("tool-log-detail-err-1");
    expect(emptyDetail).toHaveTextContent(
      TOOL_LOG_COPY.inspector.emptyArguments,
    );
    expect(emptyDetail).toHaveTextContent(TOOL_LOG_COPY.inspector.emptyResult);

    await user.click(
      within(screen.getByTestId("tool-log-row-err-2")).getByRole("button"),
    );
    const errorDetail = screen.getByTestId("tool-log-detail-err-2");
    const errorResultPre = errorDetail.querySelectorAll("pre")[1];
    expect(errorResultPre).toHaveStyle({ color: "rgb(185, 28, 28)" });
  });

  it("auto-scrolls on arriving live tool calls only when near the bottom and respects manual scroll-up", () => {
    const scrollToSpy = vi.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollTo", {
      configurable: true,
      value: scrollToSpy,
    });

    const makeEvidence = (toolCount) => ({
      turns: Array.from({ length: toolCount }, (_, index) => ({
        scenario_key: "mcp-scroll__t1",
        turn: index + 1,
        role: "agent",
        participant: "MCP Tool Agent",
        start_ms: (index + 1) * 100,
        end_ms: (index + 1) * 100 + 50,
        text: "",
        truncated: false,
        interrupted: false,
        tool_calls: [
          {
            id: `tc-scroll-${index + 1}`,
            name: `tool_${index + 1}`,
            status: "ok",
            latency_ms: 50,
            args_preview: "{}",
            result_preview: '{"ok":true}',
          },
        ],
        handoff: null,
      })),
      final: false,
    });

    const { rerender } = render(
      <ToolLog trial={MCP_TRIAL} evidence={makeEvidence(1)} isLive />,
    );
    expect(scrollToSpy).toHaveBeenCalledTimes(1);
    scrollToSpy.mockClear();

    const scrollContainer = screen.getByTestId("tool-log-scroll-container");
    Object.defineProperty(scrollContainer, "scrollHeight", {
      configurable: true,
      value: 1000,
    });
    Object.defineProperty(scrollContainer, "clientHeight", {
      configurable: true,
      value: 300,
    });
    Object.defineProperty(scrollContainer, "scrollTop", {
      configurable: true,
      value: 100,
    });
    fireEvent.scroll(scrollContainer);

    // User scrolled up -> arriving tool call must NOT yank scroll position.
    rerender(<ToolLog trial={MCP_TRIAL} evidence={makeEvidence(2)} isLive />);
    expect(scrollToSpy).not.toHaveBeenCalled();

    // User scrolls back near bottom (distance 20px <= 48px) -> auto-scroll resumes.
    Object.defineProperty(scrollContainer, "scrollTop", {
      configurable: true,
      value: 680,
    });
    fireEvent.scroll(scrollContainer);

    rerender(<ToolLog trial={MCP_TRIAL} evidence={makeEvidence(3)} isLive />);
    expect(scrollToSpy).toHaveBeenCalledTimes(1);
  });

  it("renders an error alert with retry button instead of empty copy when evidence fails with nothing cached", () => {
    const onRetryEvidence = vi.fn();

    render(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={null}
        isLive={false}
        isLoading={false}
        isFetching={false}
        isEvidenceError
        onRetryEvidence={onRetryEvidence}
      />,
    );

    expect(screen.getByTestId("tool-log-evidence-error")).toBeInTheDocument();
    expect(
      screen.getByText("Couldn't load tool calls"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No tool calls recorded.")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(onRetryEvidence).toHaveBeenCalledTimes(1);
  });

  it("keeps the error box visible and shows Retrying… while refetching after Try again", () => {
    const onRetryEvidence = vi.fn();

    render(
      <ToolLog
        trial={MCP_TRIAL}
        evidence={null}
        isLive={false}
        isLoading={false}
        isFetching
        isEvidenceError
        onRetryEvidence={onRetryEvidence}
      />,
    );

    expect(screen.getByTestId("tool-log-evidence-error")).toBeInTheDocument();
    expect(screen.queryByTestId("tool-log-empty-state")).toBeNull();
    const retryButton = screen.getByTestId("tool-log-evidence-retry");
    expect(retryButton).toBeDisabled();
    expect(retryButton).toHaveTextContent("Retrying…");
  });
});
