// A run's full results opened from a leaderboard showed only "Leaderboards /"
// before its title, and that link opened the board, not the list. The crumbs
// read `Leaderboards / <board> /`: the list, then the board with its sort.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import LeaderboardCrumbs, { cachedBoardName } from "../LeaderboardCrumbs";

const FROM = "/dashboard/develop/leaderboards/b1?sort=acc";

const clientWith = (name) => {
  const qc = new QueryClient();
  if (name !== undefined)
    qc.setQueryData(["w5", "leaderboards", "one", "b1"], {
      data: { status: true, result: { definition: { id: "b1", name } } },
    });
  return qc;
};

const renderCrumbs = (from, qc = clientWith()) =>
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <LeaderboardCrumbs from={from} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const crumbs = () =>
  within(screen.getByRole("navigation", { name: "Breadcrumb" }));

afterEach(cleanup);

describe("breadcrumb back to the leaderboard", () => {
  it("links Leaderboards to the list and the board by its name", () => {
    renderCrumbs(FROM, clientWith("Support bot models"));
    expect(
      crumbs().getByRole("link", { name: "Leaderboards" }),
    ).toHaveAttribute("href", "/dashboard/develop/leaderboards");
    expect(
      crumbs().getByRole("link", { name: "Support bot models" }),
    ).toHaveAttribute("href", FROM);
  });

  it("names the board Leaderboard when its name is not at hand", () => {
    renderCrumbs(FROM);
    expect(crumbs().getByRole("link", { name: "Leaderboard" })).toHaveAttribute(
      "href",
      FROM,
    );
  });

  it("shows only the list when opened from the list", () => {
    renderCrumbs("/dashboard/develop/leaderboards");
    expect(crumbs().getAllByRole("link")).toHaveLength(1);
  });

  it("reads no name for a missing or blank one", () => {
    expect(cachedBoardName(clientWith("  "), "b1")).toBeNull();
    expect(cachedBoardName(clientWith(), "b1")).toBeNull();
    expect(cachedBoardName(clientWith("Board"), null)).toBeNull();
  });
});
