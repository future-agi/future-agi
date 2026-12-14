import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";

const reads = { access: {}, runs: {} };
const asked = [];
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: (envId, options) => {
    asked.push(options.enabled);
    return reads.access;
  },
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRuns: () => reads.runs,
}));

const { default: RlTrainingRow } = await import("../RlTrainingRow");

const Search = () => <output>{useLocation().search}</output>;
const renderRow = (surface = "chat") =>
  render(
    <MemoryRouter initialEntries={["/env?tab=overview"]}>
      <RlTrainingRow envId="env-1" surface={surface} />
      <Search />
    </MemoryRouter>,
  );
const lockedOn = (lock) => ({ data: { locked: true, lock, sessions: [] } });

describe("RlTrainingRow", () => {
  it("asks to lock first, and opens the drawer by setting rlSetup", async () => {
    reads.access = { data: { locked: false, lock: null, sessions: [] } };
    renderRow();
    expect(
      screen.getByText("Lock versions first, so rewards stay comparable."),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Open RL training" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "?tab=overview&rlSetup=1",
    );
  });

  it("names the lock and its runs", () => {
    reads.access = lockedOn({ label: "v3" });
    reads.runs = { data: { count: 5, namedCount: 4 } };
    renderRow();
    expect(screen.getByText("Open on v3 · 4 runs")).toBeInTheDocument();
  });

  it("says why voice has none, with no button and no read", () => {
    asked.length = 0;
    renderRow("voice");
    expect(
      screen.getByText("Not for voice · sessions are text and tool calls"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(asked).toEqual([false]);
  });

  it("holds the text until the count lands, and offers a retry when rl-access fails", async () => {
    reads.access = lockedOn({ label: "v3" });
    reads.runs = { isPending: true };
    const { unmount } = renderRow();
    expect(screen.queryByText(/Open on/)).toBeNull();
    unmount();
    const refetch = vi.fn();
    reads.access = { isLoadingError: true, refetch };
    renderRow();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });
});
