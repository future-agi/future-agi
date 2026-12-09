import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import LeaderboardBoard from "../LeaderboardBoard";
import { http } from "./board-http";
import { ID, baseBoard, renderBoard, setViewport } from "./board-test-kit";

const toast = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast.enqueueSnackbar,
  closeSnackbar: toast.closeSnackbar,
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
vi.mock("../LeaderboardEditor", () => ({
  default: ({ open }) => (open ? <div data-testid="editor-stub" /> : null),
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

describe("board feedback", () => {
  it("shows a labelled skeleton while the board loads", () => {
    http.get.mockImplementation(() => new Promise(() => {}));
    const client = new QueryClient();
    render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(LeaderboardBoard, { id: ID }),
      ),
    );
    expect(
      screen.getByRole("progressbar", { name: "Loading leaderboard" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Loading leaderboard…")).not.toBeInTheDocument();
  });

  it("shows when the board was read and reads it again on Refresh", async () => {
    renderBoard();
    const line = await screen.findByTestId("leaderboard-updated");
    expect(line).toHaveTextContent("Updated a moment ago");
    const reads = http.get.mock.calls.length;
    fireEvent.click(within(line).getByRole("button", { name: "Refresh" }));
    await waitFor(() =>
      expect(http.get.mock.calls.length).toBeGreaterThan(reads),
    );
  });

  it("announces a deleted board with a toast", async () => {
    http.delete.mockResolvedValue({
      data: { status: true, result: { deleted: ID } },
    });
    renderBoard();
    fireEvent.click(
      await screen.findByRole("button", { name: "More actions" }),
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
        "Leaderboard deleted",
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });

  it("closes a toast when a run drawer opens over it", async () => {
    renderBoard();
    fireEvent.click(await screen.findByRole("button", { name: "Copy link" }));
    const key = toast.enqueueSnackbar.mock.calls.at(-1)[1].key;
    expect(toast.closeSnackbar).not.toHaveBeenCalledWith(key);
    fireEvent.click(
      (await screen.findAllByRole("link", { name: "gpt-4o" }))[0],
    );
    expect(toast.closeSnackbar).toHaveBeenCalledWith(key);
  });

  it("leaves room under the last row for the assistant button on a phone", async () => {
    setViewport(390);
    renderBoard();
    const page = await screen.findByTestId("leaderboard-board");
    expect(
      parseInt(getComputedStyle(page).paddingBottom, 10),
    ).toBeGreaterThanOrEqual(96);
  });

  it("offers Edit datasets on the unavailable-source banner", async () => {
    renderBoard({ ...baseBoard, unavailable_dataset_count: 2 });
    const banner = await screen.findByTestId("leaderboard-unavailable");
    expect(banner).toHaveTextContent("2 datasets you can't open");
    expect(banner).toHaveTextContent(
      "Future AGI can't tell whether these datasets were deleted, moved, or aren't shared with you. Their runs aren't ranked.",
    );
    expect(screen.queryByTestId("editor-stub")).not.toBeInTheDocument();
    fireEvent.click(
      within(banner).getByRole("button", { name: "Edit datasets" }),
    );
    expect(screen.getByTestId("editor-stub")).toBeInTheDocument();
  });

  it("keeps run links in the link colour in dark mode", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: baseBoard } });
    const theme = createTheme({ palette: palette("dark") });
    const client = new QueryClient();
    render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(LeaderboardBoard, { id: ID }),
      ),
      { theme },
    );
    const link = (await screen.findAllByRole("link", { name: "gpt-4o" }))[0];
    const probe = document.createElement("span");
    probe.style.color = theme.palette.text.link;
    expect(getComputedStyle(link).color).toBe(probe.style.color);
    expect(theme.palette.text.link).not.toBe(theme.palette.text.primary);
  });
});
