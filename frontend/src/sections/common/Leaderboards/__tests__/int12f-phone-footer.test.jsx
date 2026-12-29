import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import LeaderboardsList from "../LeaderboardsList";

const state = vi.hoisted(() => ({ data: [] }));
vi.mock("../LeaderboardEditor", () => ({ default: () => null }));
vi.mock("../useLeaderboards", () => ({
  useLeaderboardsList: () => ({ data: state.data }),
  useBoardLeader: () => ({ data: undefined }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("pins the 390 px count above the launcher for short and long lists", () => {
  vi.stubGlobal("matchMedia", (media) => ({
    matches: /max-width/.test(media),
    media,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
  state.data = [{ id: "one", name: "Board one" }];
  const { rerender } = render(<LeaderboardsList />);
  const count = screen.getByTestId("leaderboards-list-count");
  expect(count).toHaveTextContent("1 leaderboard");
  const footer = count.parentElement;
  expect(footer).toHaveStyle({ position: "sticky", marginTop: "auto" });
  const css = [...document.querySelectorAll("style")]
    .map((style) => style.textContent)
    .join("");
  const footerClass = [...footer.classList].find((name) =>
    name.startsWith("css-"),
  );
  expect(
    css.match(new RegExp(`\\.${footerClass}\\{([^}]*)\\}`))?.[1],
  ).toContain("bottom:var(--fa-fab-gutter, 0px)");

  state.data = Array.from({ length: 20 }, (_, i) => ({
    id: String(i),
    name: `Board ${i}`,
  }));
  rerender(<LeaderboardsList />);
  expect(screen.getByTestId("leaderboards-list-count").parentElement).toBe(
    footer,
  );
  expect(count).toHaveTextContent("20 leaderboards");
  expect(screen.queryByText(/for shortcuts/)).not.toBeInTheDocument();
});
