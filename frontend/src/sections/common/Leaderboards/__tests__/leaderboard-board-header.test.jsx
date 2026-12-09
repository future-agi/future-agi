import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import { http } from "./board-http";
import { renderBoard, setViewport } from "./board-test-kit";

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

beforeEach(() => {
  vi.clearAllMocks();
  setViewport(1280);
});
afterEach(cleanup);

describe("board page header", () => {
  it("shows the title as the page heading", async () => {
    renderBoard();
    expect(
      await screen.findByRole("heading", { level: 1, name: "Release" }),
    ).toBeInTheDocument();
  });

  it("has one breadcrumb line and no back link", async () => {
    renderBoard();
    const crumb = await screen.findByTestId("leaderboard-breadcrumb");
    expect(
      within(crumb).getByRole("link", { name: "Leaderboards" }),
    ).toHaveAttribute("href", "/dashboard/develop/leaderboards");
    expect(within(crumb).getByText("Release")).toBeInTheDocument();
    expect(screen.queryByText("← All leaderboards")).not.toBeInTheDocument();
  });

  it("moves Delete into the More actions menu and keeps Edit and Copy link", async () => {
    renderBoard();
    await screen.findByTestId("leaderboard-board");
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy link" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Delete" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "Delete “Release”?",
    );
  });

  it("uses icon buttons for Edit and Copy link on a phone", async () => {
    setViewport(375);
    renderBoard();
    await screen.findByTestId("leaderboard-board");
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy link" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "More actions" }),
    ).toBeInTheDocument();
  });
});
