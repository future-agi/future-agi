// The New / Edit leaderboard dialog reads like the Save version dialog: an
// outlined Cancel, labels above the fields with no required asterisk, the
// optional rule marked "(optional)"; and creating a board shows the same
// "Leaderboard created" toast on a wide screen and on a phone.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import LeaderboardEditor from "../LeaderboardEditor";

const h = vi.hoisted(() => ({
  options: {},
  update: { mutateAsync: vi.fn(), isPending: false },
  create: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => h.update,
  useCreateLeaderboard: () => h.create,
  useBoardDatasets: () => ({ data: [{ id: "dataset", name: "Examples" }] }),
  useBoardOptions: () => h.options,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const acc = {
  key: "eval:acc",
  name: "Accuracy",
  kind: "eval",
  output_type: "pass_fail",
  higher_is_better: true,
};
const draft = {
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: acc.key, label: null }],
  run_filter: "",
  sort: { column: acc.key, dir: "desc" },
};
const setPhone = () => {
  window.matchMedia = (query) => ({
    matches: query.includes("max-width:639"),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  });
};

beforeEach(() => {
  vi.clearAllMocks();
  h.options = { columns: [acc], catalog: [], loading: false, runs: [] };
  h.create.isPending = false;
  h.update.isPending = false;
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

describe("leaderboard dialog styling", () => {
  it("has an outlined Cancel like the Save version dialog", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(cancel).toHaveClass("MuiButton-outlined");
    expect(cancel).toHaveClass("MuiButton-colorInherit");
    expect(cancel).not.toHaveClass("MuiButton-text");
  });

  it("shows no required asterisk and marks the rule as optional", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const editor = screen.getByTestId("leaderboard-editor");
    expect(editor.querySelectorAll(".MuiFormLabel-asterisk")).toHaveLength(0);
    expect(screen.queryByText("Only include runs where")).toBeNull();
    expect(screen.getByTestId("leaderboard-filter-label")).toHaveTextContent(
      "Only include runs where (optional)",
    );
    // Still required for assistive tech and for Create.
    expect(screen.getByRole("textbox", { name: "Name" })).toBeRequired();
  });

  it("keeps sentence-case titles and labels", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    expect(screen.getByText("New leaderboard")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Rank by" })).toBeDisabled();
    expect(screen.queryByText("Rank By")).toBeNull();
  });

  it("uses the same outlined Cancel full width on a phone", () => {
    setPhone();
    render(<LeaderboardEditor open initial={draft} onClose={vi.fn()} />);
    expect(document.querySelector(".MuiDialog-paperFullScreen")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveClass(
      "MuiButton-outlined",
    );
  });
});

describe("Leaderboard created toast", () => {
  const createAndExpectToast = async () => {
    h.create.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: { id: "new-board" } } },
    });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={draft} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "Create leaderboard" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Leaderboard created",
      expect.objectContaining({ variant: "success" }),
    );
  };

  it("shows on a wide screen", async () => {
    await createAndExpectToast();
  });

  it("shows the same toast on a phone, at 390", async () => {
    setPhone();
    await createAndExpectToast();
  });
});
