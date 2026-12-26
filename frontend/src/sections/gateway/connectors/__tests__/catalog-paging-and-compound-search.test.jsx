import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  appCountText,
  filterApps,
  rankBySearch,
  suggestAppName,
} from "../catalog-model";
import { MarketplaceMetricsStrip } from "../components/PopularConnectorsStrip";

const SAMPLE_APPS = [
  {
    id: "github",
    name: "GitHub",
    categories: ["developer_tools"],
    tags: ["git", "code"],
    description: "Manage repositories, pull requests, and issues.",
  },
  {
    id: "hubspot",
    name: "HubSpot",
    categories: ["crm"],
    tags: ["crm", "sales"],
    description: "Customer relationship management platform.",
  },
  {
    id: "openai",
    name: "OpenAI",
    categories: ["ai"],
    tags: ["llm"],
    description: "AI models and assistants.",
  },
  {
    id: "slack",
    name: "Slack",
    categories: ["communication"],
    tags: ["chat"],
    description: "Team messaging.",
  },
];

describe("Marketplace partial catalog totals while paging", () => {
  it("labels interim page counts as loading/partial and final totals as complete", () => {
    expect(
      appCountText({ total: 200, shown: 200, filtered: false, complete: false }),
    ).toBe("Loading catalog… 200+ apps loaded");
    expect(
      appCountText({ total: 200, shown: 14, filtered: true, complete: false }),
    ).toBe("Showing 14 of 200+ apps (loading more…)");

    expect(
      appCountText({ total: 512, shown: 512, filtered: false, complete: true }),
    ).toBe("512 apps");
    expect(
      appCountText({ total: 512, shown: 14, filtered: true, complete: true }),
    ).toBe("Showing 14 of 512 apps");
  });

  it("marks MarketplaceMetricsStrip counts as partial while paging and final once complete", () => {
    const theme = createTheme();
    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <MarketplaceMetricsStrip
          totalApps={200}
          uniqueApps={180}
          connectableApps={120}
          connectionMethods={200}
          readyConnectionMethods={130}
          totalTools={120}
          isComplete={false}
        />
      </ThemeProvider>,
    );

    expect(
      screen.getByText("120+ ready · 180+ unique apps (loading catalog…)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("130+ ready · 200+ connection methods (loading catalog…)"),
    ).toBeInTheDocument();

    rerender(
      <ThemeProvider theme={theme}>
        <MarketplaceMetricsStrip
          totalApps={512}
          uniqueApps={480}
          connectableApps={350}
          connectionMethods={512}
          readyConnectionMethods={360}
          totalTools={350}
          isComplete
        />
      </ThemeProvider>,
    );

    expect(
      screen.getByText("350 ready · 480 unique apps"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("360 ready · 512 connection methods"),
    ).toBeInTheDocument();
  });
});

describe("Marketplace compound-name search normalization", () => {
  it("matches spaced, cased, and hyphenated compound names to canonical connectors", () => {
    for (const query of ["git hub", "  Git   Hub  ", "GIT HUB", "git-hub"]) {
      const results = rankBySearch(SAMPLE_APPS, query);
      expect(results.map((app) => app.id)).toContain("github");
      expect(results[0].id).toBe("github");
    }

    expect(rankBySearch(SAMPLE_APPS, "hub spot").map((a) => a.id)).toContain(
      "hubspot",
    );
    expect(rankBySearch(SAMPLE_APPS, "open ai").map((a) => a.id)).toContain(
      "openai",
    );
  });

  it("suggests canonical compound connectors on empty-state typos without unrelated false positives", () => {
    const baseFilters = { view: "all", category: null, auth: null };
    expect(
      suggestAppName(SAMPLE_APPS, { ...baseFilters, search: "git hubb" }),
    ).toBe("GitHub");
    expect(
      suggestAppName(SAMPLE_APPS, { ...baseFilters, search: "hub spott" }),
    ).toBe("HubSpot");

    // Non-match controls return empty results and no false-positive suggestion.
    expect(
      filterApps(SAMPLE_APPS, { ...baseFilters, search: "zzz qqq" }),
    ).toEqual([]);
    expect(
      suggestAppName(SAMPLE_APPS, { ...baseFilters, search: "zzz qqq" }),
    ).toBeNull();
    expect(
      filterApps(SAMPLE_APPS, { ...baseFilters, search: "a b" }),
    ).toEqual([]);
  });
});
