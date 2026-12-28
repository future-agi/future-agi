import React from "react";
import { describe, expect, it, vi } from "vitest";

import { render, screen } from "src/utils/test-utils";

// The server's own answer: a rotated key that kept its name, another key, one
// that is no longer known, and requests without a key. The server's test
// (futureagi/agentcc/tests/test_cost_by_api_key_answer.py) keeps this file
// equal to what it sends.
import answer from "../../../../../api_contracts/gateway/fixtures/cost-by-api-key.json";
import CostAnalytics from "./CostAnalytics";

const charts = vi.hoisted(() => ({}));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts[props.type] = props;
    return null;
  },
}));
vi.mock("./hooks/useAnalyticsCost", () => ({
  useAnalyticsCost: () => ({ isLoading: false, data: answer }),
}));

describe("Cost by API key with the server's answer", () => {
  it("opens the requests of each key, and tells two keys with one name apart", () => {
    render(
      <CostAnalytics
        start="2026-12-26T11:00:00Z"
        end="2026-12-26T12:00:00Z"
        groupBy="api_key_id"
      />,
    );
    const links = screen
      .getAllByRole("link")
      .map((link) => [
        link.getAttribute("aria-label"),
        new URL(link.href).searchParams.get("api_key_id"),
      ]);
    const before = "Shop chat (sk-agentcc-aaaa…)";
    const after = "Shop chat (sk-agentcc-bbbb…)";
    expect(links).toEqual([
      [`View requests for ${before}`, "key_before"],
      [`View requests for ${after}`, "key_after"],
      ["View requests for Support bot", "key_bot"],
      ["View requests for key_gone", "key_gone"],
      ["View range for unknown", null],
    ]);
    expect(
      screen
        .getAllByRole("link")
        .map((link) => link.closest("[row-id]").getAttribute("row-id")),
    ).toEqual(["key_before", "key_after", "key_bot", "key_gone", "unknown"]);
    for (const name of [before, after]) {
      expect(screen.getByText(name)).toBeInTheDocument();
      expect(charts.bar.options.xaxis.categories).toContain(name);
      expect(charts.donut.options.labels).toContain(name);
    }
    // A shade of its own for each, the same in both charts.
    expect(charts.bar.options.colors[0]).not.toBe(charts.bar.options.colors[1]);
    expect(charts.donut.options.colors.slice(0, 2)).toEqual(
      charts.bar.options.colors.slice(0, 2),
    );
  });
});
