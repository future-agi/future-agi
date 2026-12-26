import { describe, it, expect, vi } from "vitest";
import { renderWithRouter, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";

const reads = { access: {}, runs: {} };
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => reads.access,
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRuns: () => reads.runs,
}));

const { default: RlTrainingRow } = await import("../RlTrainingRow");

const Search = () => <output>{useLocation().search}</output>;
const renderRow = () =>
  renderWithRouter(
    <>
      <RlTrainingRow envId="env-1" />
      <Search />
    </>,
    { route: "/env?tab=overview" },
  );
const lockedOn = (lock, more) => ({
  data: { locked: true, lock, sessions: [], ...more },
});
const VOICE_REASON =
  "RL sessions run chat environments only; this environment is a voice environment.";
const refused = { rlAvailable: false, unavailableReason: VOICE_REASON };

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

  it("offers no button until rl-access answers", () => {
    reads.access = { isPending: true };
    renderRow();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("asks to lock first over rl-access's reason until there's a lock", () => {
    reads.access = {
      data: { locked: false, lock: null, sessions: [], ...refused },
    };
    renderRow();
    expect(
      screen.getByText("Lock versions first, so rewards stay comparable."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open RL training" }),
    ).toBeInTheDocument();
  });

  it("names a refused lock alongside the reason, and keeps the button", () => {
    reads.access = lockedOn({ label: "v3" }, refused);
    reads.runs = { data: { count: 0, namedCount: 0 } };
    renderRow();
    expect(
      screen.getByText(`Open on v3 · ${VOICE_REASON}`),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open RL training" }),
    ).toBeInTheDocument();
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
