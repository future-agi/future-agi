import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import HubReviewPage from "../HubReviewPage";
import FileViewer, { LINES_AT_ONCE, partsOf } from "../components/FileViewer";
import { changedFiles } from "../lib/diff";
import review from "../__fixtures__/review-submission.json";
import rules from "../__fixtures__/rules.json";
import me from "../__fixtures__/me-maintainer.json";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// What a maintainer approves is what the review page shows: a picture as a
// picture, a long file to its end, and the lines an update changes, file by
// file.

const BASE = `/omega-hub/v1/review/submissions/${review.id}`;
const PNG = { path: "docs/shot.png", bytes: 102400, lang: "image" };
const row = {
  ...review,
  status: "in_review",
  previousVersion: { version: "0.9.0" },
  files: [...review.files, PNG],
};
const picture = new Blob(["png"], { type: "image/png" });

function openReview({ diff = null, routes = [] } = {}) {
  respond([
    ...routes,
    ["get", "/omega-hub/v1/me", me],
    ["get", "/omega-hub/v1/rules", rules],
    ["get", BASE, row],
    ["get", `${BASE}/diff`, { diff }],
    ["get", `${BASE}/files/${PNG.path}`, picture],
    ["get", new RegExp(`^${BASE}/files/`), "x = 1\n"],
  ]);
  return renderAt(<HubReviewPage />, {
    path: "/dashboard/hub/review/:id",
    at: `/dashboard/hub/review/${review.id}`,
  });
}

const fileRow = (path) =>
  screen
    .getAllByTestId("hub-file-row")
    .find((node) => node.dataset.path === path);

// jsdom has neither of these. They stay in place until every page is closed.
const original = {
  create: URL.createObjectURL,
  revoke: URL.revokeObjectURL,
};
beforeEach(() => {
  URL.createObjectURL = vi.fn(() => "blob:shot");
  URL.revokeObjectURL = vi.fn();
});
afterAll(() => {
  URL.createObjectURL = original.create;
  URL.revokeObjectURL = original.revoke;
});

describe("Review: pictures", () => {
  it("shows a picture of the submission, loaded with the reviewer's session", async () => {
    openReview();
    await screen.findByTestId("hub-review-files");
    fireEvent.click(fileRow(PNG.path));
    const image = await screen.findByRole("img", { name: PNG.path });
    expect(image).toHaveAttribute("src", "blob:shot");
    expect(URL.createObjectURL).toHaveBeenCalledWith(picture);
    expect(
      calls.filter((call) => call.path === `${BASE}/files/${PNG.path}`),
    ).toHaveLength(1);
    expect(screen.queryByText(/not shown here/)).not.toBeInTheDocument();
    fireEvent.error(image);
    expect(screen.getByText(/does not open as one/)).toBeInTheDocument();
  });

  it("gives the picture's address back when another file is opened", async () => {
    openReview();
    await screen.findByTestId("hub-review-files");
    fireEvent.click(fileRow(PNG.path));
    await screen.findByRole("img", { name: PNG.path });
    fireEvent.click(fileRow("README.md"));
    await waitFor(() =>
      expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:shot"),
    );
    expect(
      screen.queryByRole("img", { name: PNG.path }),
    ).not.toBeInTheDocument();
  });

  it("says a picture did not load rather than that it is not shown", async () => {
    openReview({
      routes: [
        [
          "get",
          `${BASE}/files/${PNG.path}`,
          { error: { message: "The store is away." } },
          410,
        ],
      ],
    });
    await screen.findByTestId("hub-review-files");
    fireEvent.click(fileRow(PNG.path));
    expect(await screen.findByText("The store is away.")).toBeInTheDocument();
    expect(screen.queryByText(/not shown here/)).not.toBeInTheDocument();
  });
});

describe("File viewer: a long file", () => {
  const theme = createTheme({ palette: palette("light"), typography });
  const show = (props) =>
    render(
      <ThemeProvider theme={theme}>
        <FileViewer path="long.mjs" {...props} />
      </ThemeProvider>,
    );
  const text = (count) =>
    Array.from({ length: count }, (_, n) => `line ${n + 1}`).join("\n");
  const total = LINES_AT_ONCE + 2;

  it("says how many lines are shown, and shows the rest on a press", () => {
    show({ text: text(total) });
    const note = screen.getByTestId("hub-file-more-lines");
    expect(note).toHaveTextContent(
      `Showing the first ${LINES_AT_ONCE.toLocaleString("en-GB")} of ${total.toLocaleString("en-GB")} lines.`,
    );
    expect(screen.queryByText(`line ${total}`)).not.toBeInTheDocument();
    fireEvent.click(within(note).getByRole("button", { name: "Show 2 more" }));
    expect(screen.getByText(`line ${total}`)).toBeInTheDocument();
    expect(screen.queryByTestId("hub-file-more-lines")).not.toBeInTheDocument();
  }, 30000);

  it("draws the lines around a finding far down, and says which are left out", () => {
    const all = LINES_AT_ONCE * 2;
    const marked = all - 1000;
    show({
      text: text(all),
      marks: [{ line: marked, kind: "finding", rule: "eval", text: "eval()" }],
    });
    // Reading the pane's text once is much faster than one query per line.
    const drawn = (...lines) => {
      const { textContent } = screen.getByTestId("hub-file-pane");
      return lines.map((line) => textContent.includes(`line ${line}`));
    };
    expect(
      drawn(LINES_AT_ONCE, marked - 20, marked, marked + 20),
    ).not.toContain(false);
    expect(
      drawn(LINES_AT_ONCE + 1, marked - 21, marked + 21, all),
    ).not.toContain(true);
    expect(screen.getByTestId("hub-file-left-out")).toHaveTextContent(
      "Lines 5,001 to 8,979 are left out here.",
    );
    const note = screen.getByTestId("hub-file-more-lines");
    expect(note).toHaveTextContent(
      "Showing 5,041 of 10,000 lines: the first 5,000 and those around each mark.",
    );
    const more = within(note).getByRole("button");
    expect(more).toHaveTextContent("Show 4,959 more");
    fireEvent.click(more);
    expect(drawn(LINES_AT_ONCE + 1, marked, all)).not.toContain(false);
    expect(screen.queryByTestId("hub-file-left-out")).not.toBeInTheDocument();
    expect(screen.queryByTestId("hub-file-more-lines")).not.toBeInTheDocument();
  }, 30000);

  it("never takes lines away when more are shown", () => {
    // A mark just before the end of the first part, and one just before the
    // end of the part after a press.
    const marks = [{ line: 4998 }, { line: 9990 }];
    const before = partsOf(20000, 5000, marks);
    expect(before).toEqual([
      [1, 5018],
      [9970, 10010],
    ]);
    const after = partsOf(20000, 10000, marks);
    expect(after).toEqual([[1, 10010]]);
  });

  it("draws the end of a file that ends soon after its first part", () => {
    show({
      text: text(total),
      marks: [{ line: total, kind: "finding", rule: "eval", text: "eval()" }],
    });
    expect(screen.getByText(`line ${total}`)).toBeInTheDocument();
    expect(screen.getByTestId("hub-file-finding")).toHaveTextContent("eval()");
  }, 30000);

  it("says nothing about a file that is shown whole", () => {
    show({ text: text(3) });
    expect(screen.queryByTestId("hub-file-more-lines")).not.toBeInTheDocument();
  });
});

// The `diff` step as the checker writes it (services/omega-hub-checker
// diffVersions): one text per changed or added file.
const DIFF = {
  previous: "0.9.0",
  files: {
    added: ["helper.mjs", "docs/shot.png"],
    removed: ["old.mjs"],
    changed: ["main.mjs", "data.json"],
  },
  manifest: [{ field: "version", before: "0.9.0", after: "1.0.0" }],
  highlights: ["new keys: API_KEY"],
  text: {
    "main.mjs":
      "--- main.mjs (previous)\n+++ main.mjs\n-2: const a = 1;\n+2: const a = 2;\n",
    "data.json": "--- data.json\n+++ data.json\n@@ too large to diff @@\n",
    "helper.mjs":
      "--- helper.mjs (previous)\n+++ helper.mjs\n-1: \n+1: import { run } from 'node:test';\n",
    "docs/shot.png":
      "--- docs/shot.png (previous)\n+++ docs/shot.png\n-1: \n+1: PNG\n",
  },
};

describe("Review: what an update changes", () => {
  const openChanges = async (diff) => {
    openReview({ diff });
    fireEvent.click(await screen.findByTestId("hub-review-tab-diff"));
    return screen.findByTestId("hub-diff");
  };
  const change = (path) =>
    screen
      .getAllByTestId("hub-diff-file")
      .find((node) => node.dataset.path === path);

  it("shows the changed lines under each file's name", async () => {
    const changes = await openChanges(DIFF);
    expect(changes).not.toHaveTextContent("[object Object]");
    expect(change("main.mjs")).toHaveTextContent("-2: const a = 1;");
    expect(change("main.mjs")).toHaveTextContent("+2: const a = 2;");
    expect(change("helper.mjs")).toHaveTextContent(
      "+1: import { run } from 'node:test';",
    );
  });

  it("says when a change has no lines to read, and opens the file itself", async () => {
    await openChanges(DIFF);
    expect(change("data.json")).toHaveTextContent(
      "Read the whole file instead.",
    );
    expect(change("docs/shot.png")).toHaveTextContent("Open it to see it.");
    expect(change("docs/shot.png")).not.toHaveTextContent("+1: PNG");
    fireEvent.click(screen.getByRole("button", { name: "Open docs/shot.png" }));
    expect(
      await screen.findByRole("img", { name: "docs/shot.png" }),
    ).toBeInTheDocument();
  });

  it("lists a changed file the report has no text for", () => {
    const rows = changedFiles({
      files: { changed: ["b.mjs"], added: ["a.mjs"] },
      text: { "a.mjs": "+1: x\n" },
    });
    expect(rows).toEqual([
      { path: "a.mjs", lines: ["+1: x"] },
      { path: "b.mjs", lines: null },
    ]);
  });

  it("still reads a report that holds one text for every file", () => {
    expect(changedFiles({ text: "--- a\n+++ a\n+1: x" })).toEqual([
      { path: "", lines: ["--- a", "+++ a", "+1: x"] },
    ]);
    expect(changedFiles({ text: "" })).toEqual([]);
    expect(changedFiles(null)).toEqual([]);
  });
});
