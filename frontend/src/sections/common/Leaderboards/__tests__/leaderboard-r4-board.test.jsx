// Round 4 of the leaderboard fixes: words, widths, phone overlaps.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { http } from "./board-http";
import { baseBoard, renderBoard, setViewport } from "./board-test-kit";

const toast = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("notistack", () => toast);
vi.mock("src/utils/utils", async (importOriginal) => ({
  ...(await importOriginal()),
  copyToClipboard: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: h } = await import("./board-http");
  return {
    ...real,
    default: { ...real.default, get: h.get, delete: h.delete, patch: h.patch },
  };
});
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => http.navigate,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const gap = {
  ...baseBoard,
  count: 3,
  unranked: [
    {
      run_id: "r9",
      name: "mini · z",
      dataset: "Alpha",
      tags: [],
      rank: null,
      values: { "ops:latency": 100 },
      n: {},
    },
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  setViewport(1280);
});
afterEach(cleanup);

describe("board header words", () => {
  it("says a board with no rule includes every finished run, in plain words", async () => {
    renderBoard();
    const rule = await screen.findByTestId("leaderboard-rule");
    expect(rule).toHaveTextContent("Includes every finished run");
    expect(screen.queryByText("Runs where")).not.toBeInTheDocument();
  });

  it("shows a written rule after 'Only runs where'", async () => {
    renderBoard({
      ...baseBoard,
      definition: { ...baseBoard.definition, run_filter: "tag = gold" },
    });
    const rule = await screen.findByTestId("leaderboard-rule");
    expect(rule).toHaveTextContent("tag = gold");
    expect(screen.getByText("Only runs where")).toBeInTheDocument();
  });
});

describe("board layout", () => {
  it("lets the ranked table use the content width", async () => {
    renderBoard();
    const frame = await screen.findByTestId("leaderboard-table-frame");
    expect(frame.style.maxWidth).toBe("");
    expect(getComputedStyle(frame).maxWidth).not.toMatch(/^\d+px$/);
  });

  it("drops the leader strip that repeated row 1 and names the rule in the counts line", async () => {
    renderBoard();
    const counts = await screen.findByTestId("leaderboard-counts");
    expect(screen.queryByTestId("leaderboard-leader-summary")).toBeNull();
    expect(counts).toHaveTextContent(
      "2 runs ranked by Accuracy, highest first",
    );
  });

  it("caps the page at the product width and centres it, the table filling it", async () => {
    renderBoard();
    const board = await screen.findByTestId("leaderboard-board");
    expect(getComputedStyle(board).maxWidth).toBe("1040px");
    expect(getComputedStyle(board).marginLeft).toBe("auto");
    const frame = await screen.findByTestId("leaderboard-table-frame");
    expect(frame.style.width).toBe("");
    expect(getComputedStyle(frame).width).not.toBe("fit-content");
  });
});

describe("not scored words", () => {
  it("says 'Not scored on this run' instead of 'No data'", async () => {
    renderBoard(gap);
    const row = await screen.findByTestId("leaderboard-row-unranked");
    const chip = within(row).getByTestId("leaderboard-no-data");
    expect(chip).toHaveTextContent("Not scored on this run");
    expect(chip).not.toHaveTextContent("No data");
  });
});

describe("best marker", () => {
  it("is larger than a 6px dot", async () => {
    renderBoard();
    const marker = (await screen.findAllByTestId("leaderboard-best-marker"))[0];
    const px = (v) => Number.parseFloat(v) || 0;
    const cs = getComputedStyle(marker);
    expect(px(cs.width)).toBeGreaterThanOrEqual(12);
    expect(cs.borderRadius).not.toBe("50%");
  });
});

describe("phone", () => {
  beforeEach(() => setViewport(390));

  it("keeps card values clear of the floating assistant button", async () => {
    renderBoard();
    const card = (await screen.findAllByTestId("leaderboard-card"))[1];
    const metrics = card.querySelector("[data-col]").parentElement;
    const pr = Number.parseFloat(getComputedStyle(metrics).paddingRight);
    // The button is 40px wide, 12px from the edge; the page and card already
    // inset the values by 16 + 12.
    expect(pr).toBeGreaterThanOrEqual(28);
  });

  it("confirms Copy link inline, without a toast over the cards", async () => {
    renderBoard();
    const btn = await screen.findByRole("button", { name: "Copy link" });
    fireEvent.click(btn);
    expect(await screen.findByRole("status")).toHaveTextContent("Copied");
    expect(toast.enqueueSnackbar).not.toHaveBeenCalled();
    await waitFor(() => expect(btn).toBeInTheDocument());
  });
});

describe("desktop copy link", () => {
  it("still raises the toast", async () => {
    renderBoard();
    fireEvent.click(await screen.findByRole("button", { name: "Copy link" }));
    expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("Link copied"),
      expect.anything(),
    );
  });
});
