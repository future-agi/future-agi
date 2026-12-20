import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { paths } from "src/routes/paths";
import { palette } from "src/theme/palette";
import CauseRows from "../CauseRows";
import MixBar from "../MixBar";
import RequestShares from "../RequestShares";
import { mixModel } from "../whyApi";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// A number over every topic that moved with who asked: the "Different
// requests" bar under the chart, and "Which requests" in the new kind of
// request's cause row.

const theme = createTheme({ palette: palette("light") });
const wrap = (node) =>
  render(<ThemeProvider theme={theme}>{node}</ThemeProvider>);

const MIX = {
  before: 75.1,
  after: 70.7,
  delta: -4.4,
  new_part: -2.5,
  same_part: -1.9,
  counterfactual: 73.2,
  shares: [
    { topic_id: "refund", name: "Refund status", before: 31, after: 28 },
    {
      topic_id: "cancel",
      name: "Cancel subscription",
      before: 0,
      after: 6,
      new: true,
    },
  ],
};
const RESULT = {
  verdict: { kind: "mix" },
  cause_event_id: "traffic:cancel",
  decompose: { mix: MIX },
};
const SHARES = [
  { key: "refund", name: "Refund status", before: 31, after: 28 },
  { key: "cancel", name: "Cancel subscription", before: 0, after: 6 },
];

describe("The Different requests bar", () => {
  it("splits the move into new and same requests, each as wide as its part", () => {
    wrap(<MixBar model={mixModel(RESULT, true)} unit="%" digits={1} />);
    const bar = screen.getByRole("group", {
      name: "The change by kind of request",
    });
    const parts = within(bar).getAllByTestId("why-mix-part");
    expect(parts.map((part) => part.textContent)).toEqual([
      "New requests −2.5",
      "Same requests −1.9",
    ]);
    expect(parts[0]).toHaveAccessibleName("Different requests came in −2.5");
    expect(parts[1]).toHaveAccessibleName("Same requests handled worse −1.9");
    // 2.5 and 1.9 of the 4.4 points.
    expect(parts.map((part) => part.dataset.share)).toEqual(["0.57", "0.43"]);
  });

  it("draws nothing without a split", () => {
    wrap(<MixBar model={null} />);
    expect(screen.queryByTestId("why-mix-bar")).toBeNull();
  });
});

describe("Which requests", () => {
  it("lists each topic's share before and after", () => {
    wrap(<RequestShares rows={SHARES} />);
    expect(screen.getByText("Which requests")).toBeInTheDocument();
    const rows = screen.getAllByTestId("why-request-share");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Refund status31% → 28%",
      "Cancel subscription0% → 6%",
    ]);
  });

  it("sits in the cause row of the new kind of request", () => {
    const row = {
      key: "c",
      label: "Cancel subscription",
      lanes: ["traffic"],
      at: "2026-11-26T00:00:00Z",
      shown: -2.5,
      cause: true,
      diff: [],
      shares: SHARES,
    };
    wrap(<CauseRows rows={[row]} unit="%" digits={1} delta={-4.4} worse />);
    fireEvent.click(screen.getByTestId("why-cause-name"));
    const body = screen.getByTestId("why-cause-body");
    expect(within(body).getByText("Which requests")).toBeInTheDocument();
    expect(within(body).getAllByTestId("why-request-share")).toHaveLength(2);
  });

  it("opens a part cause's own explanation from its row", () => {
    const part = {
      key: "r",
      label: "Refund status",
      lanes: ["traffic"],
      shown: -2.2,
      cause: false,
      diff: [],
      explanationId: "e-refund",
    };
    const { unmount } = wrap(
      <MemoryRouter>
        <CauseRows
          rows={[part]}
          unit="%"
          digits={1}
          delta={-5.1}
          projectId="p1"
        />
      </MemoryRouter>,
    );
    const link = screen.getByRole("link", {
      name: "Open the explanation of Refund status",
    });
    expect(link).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.why("p1", "e-refund"),
    );
    unmount();
    // No saved explanation of its own: no link.
    const alone = { ...part, explanationId: null };
    wrap(
      <CauseRows
        rows={[alone]}
        unit="%"
        digits={1}
        delta={-5.1}
        projectId="p1"
      />,
    );
    expect(screen.queryByTestId("why-cause-story")).toBeNull();
  });

  it("marks the new kind of request among the shares", () => {
    const shares = [{ ...SHARES[1], isNew: true }, SHARES[0]];
    wrap(<RequestShares rows={shares} />);
    const rows = screen.getAllByTestId("why-request-share");
    expect(rows[0]).toHaveTextContent("Cancel subscription0% → 6%");
    expect(rows[0]).toHaveAttribute("data-new", "true");
    expect(rows[1]).not.toHaveAttribute("data-new");
  });

  it("draws nothing with no shares", () => {
    wrap(<RequestShares rows={[]} />);
    expect(screen.queryByTestId("why-request-shares")).toBeNull();
  });
});
