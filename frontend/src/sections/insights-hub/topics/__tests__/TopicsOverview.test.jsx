import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { sampleText, topicsOverview } from "../topicsFromInsights";

const state = vi.hoisted(() => ({ query: null, lenses: [], sources: {} }));
vi.mock("../topicsApi", () => ({
  useTopicSources: () => ({ sources: state.sources }),
  useTopicsOverview: (projectId, lens) => {
    state.lenses.push(lens);
    return state.query;
  },
}));

import TopicsOverview from "../TopicsOverview";

const run = runFixture.result;
const config = configsFixture.result.configs.find(
  (c) => c.id === run.config_id,
);
const theme = createTheme({ palette: palette("light"), typography });
const HUB = "/dashboard/insights";

const renderAt = (search = "") =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[`${HUB}/p1/topics${search}`]}>
        <Routes>
          <Route
            path={`${HUB}/:observeId/topics`}
            element={<TopicsOverview />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

// Every text node, space-joined, as innerText would read the page.
const pageText = (root) => {
  const parts = [];
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) parts.push(walk.currentNode.nodeValue);
  return parts.join(" ");
};

const query = (patch) => ({
  source: null,
  overview: null,
  isLoading: false,
  isError: false,
  refetch: vi.fn(),
  ...patch,
});
const withRun = (latest) =>
  query({
    source: { config: { ...config, latest_run: latest }, run: null },
  });

beforeEach(() => {
  state.lenses = [];
  state.sources = {};
  state.query = query({
    source: { config, run },
    overview: topicsOverview("short", config, run),
  });
});

describe("TopicsOverview", () => {
  it("shows each topic with its sessions, labelled as a sample", () => {
    renderAt("?lens=short");
    expect(state.lenses).toContain("short");
    expect(
      screen.getByText("Where it falls short · 3 topics"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Unverified Claims and Fabricated Facts"),
    ).toBeInTheDocument();
    expect(screen.getByText("30")).toBeInTheDocument();
    // The column header and the legend's swatch.
    expect(screen.getAllByText("Resolved")).toHaveLength(2);
    // The date is local time (formatDay), so it comes from the same helper.
    const name = sampleText(topicsOverview("short", config, run).sample);
    expect(name).toMatch(/^From report · sample of 108 · as of /);
    expect(screen.getByRole("link", { name })).toHaveAttribute(
      "href",
      `${HUB}/p1/reports?report=${config.id}&run=${run.id}`,
    );
  });

  it("links each row to its topic page", () => {
    renderAt("?lens=short");
    expect(
      screen.getByRole("link", {
        name: /^Unverified Claims and Fabricated Facts/,
      }),
    ).toHaveAttribute(
      "href",
      `${HUB}/p1/topics/short/a55e9078defc`,
    );
  });

  it("keeps to the text budget: labels and numbers, no sentences", () => {
    const { container } = renderAt("?lens=short");
    const words = pageText(container)
      .split(/\s+/)
      .filter((w) => /\w/.test(w));
    expect(words.length).toBeLessThanOrEqual(70);
    container.querySelectorAll("p, span, div, a").forEach((node) => {
      if (node.children.length) return;
      expect(node.textContent.split(/\s+/).length).toBeLessThanOrEqual(12);
    });
  });

  it("labels a report with no topics as a sample too", () => {
    state.query = query({
      source: { config, run },
      overview: { ...topicsOverview("short", config, run), topics: [] },
    });
    renderAt("?lens=short");
    expect(screen.getByText("No topics in this report")).toBeInTheDocument();
    expect(
      screen.getByText(/^From report · sample of 108/),
    ).toBeInTheDocument();
  });

  it("drops the Resolved column when no topic has outcomes", () => {
    const overview = topicsOverview("want", config, {
      ...run,
      result: {
        totals: { count: 4 },
        categories: [
          { id: "x", name: "Billing", level: 1, stats: { count: 4 } },
        ],
      },
    });
    state.query = query({ source: { config, run }, overview });
    renderAt("?lens=want");
    expect(screen.getByText("Billing")).toBeInTheDocument();
    expect(screen.queryAllByText("Resolved")).toHaveLength(0);
  });

  it("opens the first lens with a finished report, and switches in the URL", () => {
    state.sources = { want: null, short: { config, run }, feel: null };
    renderAt();
    expect(state.lenses.at(-1)).toBe("short");
    fireEvent.click(screen.getByRole("button", { name: "How it feels" }));
    expect(state.lenses.at(-1)).toBe("feel");
  });

  it("opens the first lens when no lens has a finished report", () => {
    renderAt();
    expect(state.lenses.at(-1)).toBe("want");
  });

  it("offers one action, Run report, for a lens with no report, labelled", () => {
    state.query = query();
    renderAt("?lens=want");
    expect(screen.getByText("No report yet")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Run report" })).toHaveAttribute(
      "href",
      `${HUB}/p1/reports?new=1&lens=usage`,
    );
    expect(
      screen.getByText("From report · no sample yet"),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "failed",
      { status: "failed" },
      "Last report failed",
      1,
      "From report · no sample yet",
    ],
    [
      "running",
      { status: "running", sample_size: 300 },
      "Report running",
      0,
      "From report · sample of 300 · running",
    ],
    [
      "cancelled",
      { status: "cancelled" },
      "No finished report",
      1,
      "From report · no sample yet",
    ],
  ])("says when the only report is %s", (_, latest, title, actions, label) => {
    state.query = withRun(latest);
    renderAt("?lens=short");
    expect(screen.getByText(title)).toBeInTheDocument();
    expect(
      screen.queryAllByRole("link", { name: "Run report" }),
    ).toHaveLength(actions);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it.each([
    ["loading", () => expect(screen.queryByText(/topics$/)).toBeNull()],
    [
      "error",
      () => {
        screen.getByText("Could not load topics");
        screen.getByText("From report · no sample yet");
      },
    ],
    [
      "empty",
      () => {
        screen.getByText("No report yet");
        screen.getByText("From report · no sample yet");
      },
    ],
  ])("previews the %s state", (preview, check) => {
    renderAt(`?lens=short&state=${preview}`);
    check();
  });
});
