import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import axios from "src/utils/axios";

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import CauseRows from "../CauseRows";
import LaneDetail from "../LaneDetail";
import RuledOut from "../RuledOut";
import WhyPage from "../WhyPage";
import { laneDetail, shareText } from "../markedDetail";
import { GATEWAY_EVENT, costOverlapExplanation } from "./whyFixtures";

// A gateway or knowledge-base change, as its marker named it: the gateway's
// rule in a code box with the share of runs it routes, and the document
// with how often replies found it before and after.

const theme = createTheme({ palette: palette("light") });
const wrap = (node) =>
  render(<ThemeProvider theme={theme}>{node}</ThemeProvider>);

const RULE = "Runs over 8k tokens → larger model";
const GATEWAY = {
  id: "gateway:marked-1:20261128T0920",
  kind: "gateway",
  at: "2026-11-28T09:20:00+00:00",
  label: "Long-run routing",
  diff: { rule: RULE, routed_share: 0.46 },
};
const KB = {
  id: "kb:marked-2:20261128T0920",
  kind: "kb",
  at: "2026-11-28T09:20:00+00:00",
  label: "Refund policy refresh",
  diff: { doc: "refund-policy.md", found_before: 0.62, found_after: 0.18 },
};

describe("laneDetail", () => {
  it("reads a gateway's rule and routed share", () => {
    expect(laneDetail(GATEWAY)).toEqual({
      kind: "gateway",
      rule: RULE,
      share: 0.46,
    });
  });

  it("reads a knowledge-base document and how often it was found", () => {
    expect(laneDetail(KB)).toEqual({
      kind: "kb",
      doc: "refund-policy.md",
      before: 0.62,
      after: 0.18,
    });
  });

  it("keeps what the marker named and drops a share out of range", () => {
    const big = { ...GATEWAY, diff: { rule: RULE, routed_share: 46 } };
    expect(laneDetail(big)).toEqual({
      kind: "gateway",
      rule: RULE,
      share: null,
    });
    const after = { ...KB, diff: { doc: "", found_after: 0.18 } };
    expect(laneDetail(after)).toEqual({
      kind: "kb",
      doc: null,
      before: null,
      after: 0.18,
    });
  });

  it("has no detail for other changes or a marker that named nothing", () => {
    const prompt = { kind: "prompt", diff: { rule: RULE, routed_share: 0.5 } };
    expect(laneDetail(null)).toBeNull();
    expect(laneDetail({ ...GATEWAY, diff: null })).toBeNull();
    expect(laneDetail({ ...GATEWAY, diff: { rule: "  " } })).toBeNull();
    expect(laneDetail({ ...KB, diff: ["refund-policy.md"] })).toBeNull();
    expect(laneDetail(prompt)).toBeNull();
  });

  it("writes a share as a whole percent", () => {
    expect(shareText(0.456)).toBe("46%");
    expect(shareText(null)).toBe("–");
  });
});

describe("LaneDetail", () => {
  it("shows a gateway's rule and the share of runs it routes", () => {
    wrap(<LaneDetail detail={laneDetail(GATEWAY)} noun="traces" />);
    const box = screen.getByRole("group", { name: "Gateway rule" });
    expect(within(box).getByTestId("why-gateway-rule-text")).toHaveTextContent(
      RULE,
    );
    expect(within(box).getByTestId("why-gateway-routes")).toHaveTextContent(
      "Routes 46% of traces",
    );
  });

  it("shows a rule alone when the marker named no share", () => {
    wrap(<LaneDetail detail={{ kind: "gateway", rule: RULE, share: null }} />);
    expect(screen.getByTestId("why-gateway-rule-text")).toBeInTheDocument();
    expect(screen.queryByTestId("why-gateway-routes")).toBeNull();
  });

  it("shows a knowledge-base document with how often replies found it", () => {
    wrap(<LaneDetail detail={laneDetail(KB)} />);
    const box = screen.getByRole("group", {
      name: "Knowledge base: refund-policy.md",
    });
    expect(within(box).getByTestId("why-kb-found")).toHaveTextContent(
      "Found in replies before 62%after 18%",
    );
  });

  it("draws nothing without a detail", () => {
    const { container } = wrap(<LaneDetail detail={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("Where a marked gateway or knowledge-base change shows", () => {
  it("opens from its cause row", () => {
    const row = {
      key: "g",
      label: "Long-run routing",
      lanes: ["gateway"],
      at: GATEWAY.at,
      shown: 0.004,
      cause: false,
      diff: [],
      detail: laneDetail(GATEWAY),
    };
    wrap(<CauseRows rows={[row]} unit="USD" digits={3} delta={0.011} />);
    fireEvent.click(screen.getByTestId("why-cause-name"));
    const body = screen.getByTestId("why-cause-body");
    expect(within(body).getByTestId("why-gateway-rule")).toHaveTextContent(
      "Routes 46% of traces",
    );
  });

  it("opens from its ruled-out row", () => {
    const row = {
      lane: "kb",
      state: "not_it",
      eventId: KB.id,
      label: KB.label,
      at: KB.at,
      comparison: null,
      grid: null,
      reason: null,
      notes: [],
      tools: { added: [], removed: [] },
    };
    wrap(<RuledOut rows={[row]} result={{ events: [KB] }} />);
    fireEvent.click(screen.getByTestId("why-ruled-out-name"));
    expect(screen.getByTestId("why-kb-detail")).toHaveTextContent(
      "Knowledge base: refund-policy.md",
    );
  });
});

describe("The gateway chip's popover", () => {
  const URL = "/dashboard/insights/p1/reports/why/e1";
  const READ_URL = "/tracer/why/explanations/e1/";
  let get = null;

  beforeEach(() => {
    setTopicsTabOverride(true);
    setWhyExplainerOverride(true);
  });

  afterEach(() => {
    get?.mockRestore();
    get = null;
    setTopicsTabOverride(null);
    setWhyExplainerOverride(null);
  });

  it("names the rule the gateway change routes by", async () => {
    const base = costOverlapExplanation();
    const events = base.result.events.map((event) =>
      event.id === GATEWAY_EVENT
        ? { ...event, diff: { rule: RULE, routed_share: 0.46 } }
        : event,
    );
    const data = costOverlapExplanation({ result: { events } });
    get = vi.spyOn(axios, "get").mockImplementation(async (url) => ({
      data: { status: true, result: url === READ_URL ? data : [] },
    }));
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[URL]}>
            <Routes>
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<WhyPage />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByRole("region", { name: "The answer" });
    fireEvent.click(
      screen.getByRole("button", { name: "Gateway, Part cause" }),
    );
    const popover = screen.getByTestId("why-chip-popover");
    expect(within(popover).getByTestId("why-gateway-rule")).toHaveTextContent(
      `Gateway rule${RULE}Routes 46% of traces`,
    );
  });
});
