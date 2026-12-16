import React from "react";
import { fireEvent, screen } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import EvalsPageHeader from "src/sections/evals/EvalsPageHeader";
import NotFoundView from "src/sections/error/not-found-view";

import { consoleLinks } from "../consoleBridge";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
}));

vi.mock("src/sections/common/Leaderboards/useLeaderboards", () => ({
  useLeaderboardsList: () => ({
    data: [
      {
        id: "lb-1",
        name: "Quality Board",
        datasets: [{ id: "ds-1", name: "Demo" }],
        columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
        sort: { column: "eval:quality", dir: "desc" },
        run_count: 1,
        updated_at: "2026-12-10T10:00:00Z",
        definition: { id: "lb-1", name: "Quality Board" },
      },
    ],
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
  useDeleteLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/common/Leaderboards/LeaderboardEditor", () => ({
  default: () => null,
}));

vi.mock("src/sections/common/Leaderboards/LeaderboardLeader", () => ({
  default: () => null,
  useRowLeader: () => ({ state: "idle", read: null }),
}));

const { default: LeaderboardsList } = await import(
  "src/sections/common/Leaderboards/LeaderboardsList"
);

const SRC_ROOT = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "../../../..",
);

describe("CommandPalette, Evals header, Leaderboards menu, and 404 DS polish", () => {
  it("uses Solar icons in consoleBridge commands and CommandPalette, without forced uppercase group labels", () => {
    const link = consoleLinks({ href: "/console", current: false })[0];
    expect(link.icon).toBe("solar:widget-linear");

    const bridgeSrc = readFileSync(
      resolve(SRC_ROOT, "sections/common/CommandPalette/consoleBridge.js"),
      "utf8",
    );
    expect(bridgeSrc).not.toMatch(/mdi:/);
    expect(bridgeSrc).toContain("solar:widget-linear");

    const cpSrc = readFileSync(
      resolve(SRC_ROOT, "sections/common/CommandPalette/CommandPalette.jsx"),
      "utf8",
    );
    expect(cpSrc).not.toMatch(/mdi:/);
    expect(cpSrc).not.toMatch(/textTransform\s*:\s*["\x27]uppercase["\x27]/);
    expect(cpSrc).toContain("solar:alt-arrow-right-linear");
    expect(cpSrc).toContain("solar:magnifer-linear");
    expect(cpSrc).toContain("solar:close-linear");
  });

  it("renders EvalsPageHeader tabs without hardcoded 24px side padding overrides", () => {
    render(<EvalsPageHeader currentTab="evaluators" />);
    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(["Evals", "Usage", "Groups"]);
    const hdrSrc = readFileSync(
      resolve(SRC_ROOT, "sections/evals/EvalsPageHeader.jsx"),
      "utf8",
    );
    expect(hdrSrc).not.toMatch(/paddingLeft:\s*"24px"/);
    expect(hdrSrc).not.toMatch(/paddingRight:\s*"24px"/);
  });

  it("renders NotFoundView with theme typography and no IBM Plex Sans override", () => {
    render(<NotFoundView />);
    expect(screen.getByText("404")).toBeInTheDocument();
    const notFoundSrc = readFileSync(
      resolve(SRC_ROOT, "sections/error/not-found-view.jsx"),
      "utf8",
    );
    expect(notFoundSrc).not.toMatch(/IBM Plex Sans/);
  });

  it("renders LeaderboardsList row Delete menu item without error.main paint before confirmation", () => {
    render(<LeaderboardsList />);
    const listSrc = readFileSync(
      resolve(SRC_ROOT, "sections/common/Leaderboards/LeaderboardsList.jsx"),
      "utf8",
    );
    expect(listSrc).not.toMatch(
      /data-testid="leaderboards-list-delete"[\s\S]{0,300}error\.main/,
    );
    const menuButtons = screen.getAllByRole("button", { name: /Actions/i });
    fireEvent.click(menuButtons[0]);
    expect(screen.getByTestId("leaderboards-list-delete")).toBeInTheDocument();
  });
});
