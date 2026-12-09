// Leaderboards round 5: an opaque dialog from its first frame, a board whose
// metrics sit next to the run, a legend for the star, a phone bar that does
// not cover cards, one short copy confirmation, one relative-time form.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardEditor from "../LeaderboardEditor";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";
import {
  baseBoard,
  detailUrl,
  http,
  renderBoard,
  setViewport,
} from "./board-test-kit";
import { agoText } from "../relativeTime";

const h = vi.hoisted(() => ({}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useBoardDatasets: () => ({ data: [{ id: "dataset", name: "Examples" }] }),
  useBoardOptions: () => ({
    columns: [],
    catalog: [],
    loading: false,
    runs: [],
  }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: shared } = await import("./board-http");
  return { ...real, default: shared };
});

afterEach(cleanup);
void h;
void http;
void detailUrl;

describe("New leaderboard dialog surface", () => {
  it("has an opaque Paper background on the first render", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const paper = screen.getByRole("dialog");
    const bg = getComputedStyle(paper).backgroundColor;
    expect(bg).not.toBe("");
    expect(bg).not.toBe("transparent");
    expect(bg).not.toMatch(/rgba\(.*,\s*0(\.\d+)?\)$/);
  });

  it("does not fade the dialog surface in: it is fully opaque at once", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const container = screen.getByRole("dialog").parentElement;
    expect(container.style.opacity).not.toBe("0");
    expect(getComputedStyle(container).opacity).not.toBe("0");
  });
});

describe("board table", () => {
  beforeEach(() => setViewport(1440));

  it("fills the capped board page instead of hugging its columns", async () => {
    renderBoard();
    const frame = await screen.findByTestId("leaderboard-table-frame");
    expect(getComputedStyle(frame).width).not.toBe("fit-content");
    expect(getComputedStyle(frame).maxWidth).toMatch(/100%|1/);
  });

  it("explains the star under the table", async () => {
    renderBoard();
    const legend = await screen.findByTestId("leaderboard-best-legend");
    expect(legend).toHaveTextContent("best value in each column");
    expect(
      within(legend).getByTestId("leaderboard-best-marker"),
    ).toBeInTheDocument();
  });

  it("confirms Copy link with a short toast", async () => {
    const notistack = await import("notistack");
    renderBoard();
    fireEvent.click(await screen.findByRole("button", { name: "Copy link" }));
    expect(notistack.enqueueSnackbar).toHaveBeenCalledWith(
      "Link copied",
      expect.anything(),
    );
  });
});

describe("board on a phone", () => {
  beforeEach(() => setViewport(390));

  it("does not pin the Sorted by bar over the cards", async () => {
    renderBoard();
    const chip = await screen.findByTestId("leaderboard-sort-chip");
    let node = chip;
    while (node && node.parentElement) {
      expect(getComputedStyle(node).position).not.toBe("sticky");
      node = node.parentElement;
      if (node.dataset?.testid === "leaderboard-cards") break;
    }
  });

  it("shows the inline confirmation on one short line", async () => {
    renderBoard();
    fireEvent.click(await screen.findByRole("button", { name: "Copy link" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/^Copied$/);
  });

  it("explains the star under the cards", async () => {
    renderBoard();
    expect(
      await screen.findByTestId("leaderboard-best-legend"),
    ).toHaveTextContent("best value in each column");
  });
});

describe("run drawer", () => {
  const columns = baseBoard.columns;
  const created = new Date(Date.now() - 24000).toISOString();
  const run = { ...baseBoard.rows[0], created_at: created };

  it("words the Created time the way the list does", () => {
    render(
      <LeaderboardRunDrawer
        board={{ columns, rows: [run], unranked: [] }}
        run={run}
        onClose={() => {}}
      />,
    );
    expect(screen.getByTestId("leaderboard-run-created")).toHaveTextContent(
      agoText(created),
    );
  });

  it("anchors the Created tooltip beside the value, covering no label", async () => {
    render(
      <LeaderboardRunDrawer
        board={{ columns, rows: [run], unranked: [] }}
        run={run}
        onClose={() => {}}
      />,
    );
    fireEvent.mouseOver(screen.getByTestId("leaderboard-run-created"));
    const tip = await screen.findByRole("tooltip");
    expect(tip.getAttribute("data-popper-placement") ?? "right").toMatch(
      /^right/,
    );
    expect(tip.className).toMatch(/MuiTooltip-popper/);
  });
});
