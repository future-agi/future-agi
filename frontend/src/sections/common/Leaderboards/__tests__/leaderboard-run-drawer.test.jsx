import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import { renderBoard, setViewport } from "./board-test-kit";

vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: h } = await import("./board-http");
  return {
    ...real,
    default: { ...real.default, get: h.get, delete: h.delete, patch: h.patch },
  };
});
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({
  default: ({ tags }) => (
    <span data-testid="tags">{tags.map((t) => t.name).join(",")}</span>
  ),
}));

beforeEach(() => {
  vi.clearAllMocks();
  setViewport(1280);
});
afterEach(cleanup);

const firstLink = async () =>
  (await screen.findAllByRole("link", { name: "gpt-4o" }))[0];

describe("run drawer on the board", () => {
  it("opens on a plain click and stays on the board", async () => {
    renderBoard();
    const link = await firstLink();
    const notPrevented = fireEvent.click(link);
    expect(notPrevented).toBe(false);
    const drawer = await screen.findByTestId("leaderboard-run-drawer");
    expect(
      within(drawer).getByRole("heading", { name: "gpt-4o" }),
    ).toBeInTheDocument();
    expect(within(drawer).getAllByText("concise-v2")).toHaveLength(2);
    expect(within(drawer).getByText("Dataset: Alpha")).toBeInTheDocument();
    expect(within(drawer).getByTestId("tags")).toHaveTextContent("gold");
    expect(screen.getByTestId("leaderboard-board")).toBeInTheDocument();
  });

  it("shows each metric with value, n, bar, rank and direction", async () => {
    renderBoard();
    fireEvent.click(await firstLink());
    const drawer = await screen.findByTestId("leaderboard-run-drawer");
    const acc = drawer.querySelector("[data-col='eval:acc']");
    expect(acc).toHaveTextContent("Accuracy");
    expect(acc).toHaveTextContent("90.0%");
    expect(acc).toHaveTextContent("Higher is better · n = 20 · Rank 1 of 2");
    expect(within(acc).getByTestId("leaderboard-bar")).toBeInTheDocument();
    const lat = drawer.querySelector("[data-col='ops:latency']");
    expect(lat).toHaveTextContent("800 ms");
    expect(lat).toHaveTextContent("Lower is better · n = 20 · Rank 2 of 2");
  });

  it("names the run's model, prompt version, experiment and when it was made", async () => {
    renderBoard();
    fireEvent.click(await firstLink());
    const drawer = await screen.findByTestId("leaderboard-run-drawer");
    const context = within(drawer).getByTestId("leaderboard-run-context");
    expect(context).toHaveTextContent("Model");
    expect(context).toHaveTextContent("gpt-4o");
    expect(context).toHaveTextContent("Prompt version");
    expect(context).toHaveTextContent("concise-v2");
    expect(context).toHaveTextContent("Experiment");
    expect(context).toHaveTextContent(/ExperimentExpCreated/);
    expect(context).toHaveTextContent(/Created\s*2 minutes ago/);
  });

  it("leaves out context a run does not have", async () => {
    renderBoard();
    fireEvent.click(
      (await screen.findAllByRole("link", { name: "claude" }))[0],
    );
    const drawer = await screen.findByTestId("leaderboard-run-drawer");
    const context = within(drawer).getByTestId("leaderboard-run-context");
    expect(context).not.toHaveTextContent("Experiment");
  });

  it("links to the full results", async () => {
    renderBoard();
    fireEvent.click(await firstLink());
    expect(
      await screen.findByRole("link", { name: "Open full results" }),
    ).toHaveAttribute("href", "/dashboard/develop/experiment/e1/data?run=r1");
  });

  it("closes on Escape and adds the run to the breadcrumb while open", async () => {
    renderBoard();
    fireEvent.click(await firstLink());
    const crumb = screen.getByTestId("leaderboard-breadcrumb");
    expect(crumb).toHaveTextContent("Leaderboards/Release/gpt-4o · concise-v2");
    fireEvent.keyDown(await screen.findByTestId("leaderboard-run-drawer"), {
      key: "Escape",
    });
    await vi.waitFor(() =>
      expect(
        screen.queryByTestId("leaderboard-run-drawer"),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId("leaderboard-breadcrumb")).not.toHaveTextContent(
      "concise-v2",
    );
  });

  it("still follows the link on a ctrl or cmd click", async () => {
    renderBoard();
    const link = await firstLink();
    expect(fireEvent.click(link, { ctrlKey: true })).toBe(true);
    expect(fireEvent.click(link, { metaKey: true })).toBe(true);
    expect(
      screen.queryByTestId("leaderboard-run-drawer"),
    ).not.toBeInTheDocument();
  });

  it("opens as a bottom sheet on a phone", async () => {
    setViewport(375);
    renderBoard();
    fireEvent.click(await firstLink());
    const drawer = await screen.findByTestId("leaderboard-run-drawer");
    expect(drawer.className).toMatch(/anchorBottom/i);
  });
});
