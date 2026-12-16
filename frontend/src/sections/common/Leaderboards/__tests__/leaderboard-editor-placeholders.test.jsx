import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { customShadows } from "src/theme/custom-shadows";
import { componentsOverrides } from "src/theme/overrides";
import LeaderboardEditor from "../LeaderboardEditor";

const h = vi.hoisted(() => ({ options: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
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

const columns = [
  {
    key: "eval:acc",
    name: "Accuracy",
    kind: "eval",
    output_type: "pass_fail",
    higher_is_better: true,
  },
];
const runs = [
  {
    id: "1",
    name: "gpt-4o · concise-v2",
    label: "#1",
    status: "Completed",
    dataset_id: "dataset",
    tags: [],
    metrics: { aggregates: { "eval:acc": { avg: 0.9, n: 10 } } },
  },
];

beforeEach(() => {
  h.options = { columns, catalog: {}, runs, loading: false };
});
afterEach(cleanup);

describe("editor placeholders", () => {
  it("tells an empty datasets select what to do", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    expect(screen.getByPlaceholderText("Choose datasets")).toBeInTheDocument();
  });

  it("tells an empty evals select to choose datasets first", () => {
    h.options = { columns: [], catalog: {}, runs: [], loading: false };
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    expect(
      screen.getByPlaceholderText("Choose datasets first, then evals"),
    ).toBeInTheDocument();
  });

  it("asks for evals once datasets are chosen", () => {
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{
          name: "B",
          dataset_ids: ["dataset"],
          columns: [],
          run_filter: "",
          sort: null,
        }}
      />,
    );
    expect(screen.getByPlaceholderText("Choose evals")).toBeInTheDocument();
  });
});

describe("editor live line", () => {
  it("sits with the run filter, not with the buttons", () => {
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{
          name: "B",
          dataset_ids: ["dataset"],
          columns: [{ key: "eval:acc", label: null }],
          run_filter: "",
          sort: null,
        }}
      />,
    );
    const line = screen.getByTestId("leaderboard-live-line");
    const filter = screen.getByTestId("leaderboard-filter-block");
    expect(within(filter).getByTestId("leaderboard-live-line")).toBe(line);
  });
});

describe("editor labels", () => {
  it("styles a focused label with no padding and no filled band inside the editor", () => {
    // jsdom resolves styles in source order, ignoring specificity, so the
    // rule itself is read: it must be scoped to the editor's own container
    // and out-rank the form's focus style (one more class).
    const theme = createTheme({
      palette: palette("dark"),
      customShadows: customShadows("dark"),
    });
    theme.components = componentsOverrides(theme);
    render(<LeaderboardEditor open onClose={vi.fn()} />, { theme });
    const box = screen.getByTestId("leaderboard-editor");
    const own = [...box.classList].find((c) => c.startsWith("css-"));
    const rules = [...document.querySelectorAll("style")]
      .flatMap((st) => [...(st.sheet?.cssRules ?? [])])
      .map((r) => r.cssText)
      .filter((t) => t.startsWith(`.${own} `) && /Mui-focused/.test(t));
    expect(rules.length).toBeGreaterThan(0);
    expect(rules[0]).toMatch(/padding: 0/);
    expect(rules[0]).toMatch(/background-color: transparent/);
    expect(rules[0].match(/\.Mui-focused/g).length).toBeGreaterThan(1);
  });

  it("says the first eval picked ranks the board while none is picked", () => {
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{
          name: "B",
          dataset_ids: ["dataset"],
          columns: [],
          run_filter: "",
          sort: null,
        }}
      />,
    );
    expect(
      screen.getByText("The first eval you pick ranks the board"),
    ).toBeInTheDocument();
  });
});
