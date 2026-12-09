// Step 30 (INT12 r3): from the trace list, Evaluate > Ask a question leads to
// the Ask AI run page, which still named an internal model to users ("Jev was
// unsure", "starting Jev…"); the Instant eval upgrade gate did too. The run
// page and the gate now say AI.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import AskRowsTable from "../AskRowsTable";
import { FEATURES } from "src/components/oss-upgrade-gate/constants";
import { toRecord } from "../useAskRun";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  useInstantEvalHistory: () => ({
    runs: [
      {
        taskId: "t-users",
        name: "Instant eval · Did the agent resolve it?",
        status: "completed",
        createdAt: new Date().toISOString(),
        unit: "users",
        rows: 11502,
        sessions: 19480,
        items: [
          {
            configId: "q1",
            question: "Did the agent resolve it?",
            answerType: "yes_no",
            labels: ["Yes", "No"],
          },
        ],
        counts: { q1: { Yes: 7506, No: 3960, __error__: 36 } },
        answered: 11502,
        pending: 0,
      },
    ],
    isLoading: false,
    hasMore: false,
    loadMore: vi.fn(),
  }),
}));

const theme = createTheme({ palette: palette("light"), typography });
const QUESTION = {
  configId: "q1",
  question: "Did the agent resolve it?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};

const user = (id, answer, counts, confidence = 0.9) =>
  toRecord(
    {
      id,
      time: "2026-10-06T09:40:00+00:00",
      user_id: id,
      end_user_id: id,
      excerpt: "Where is my order?",
      sessions: Object.values(counts).reduce((s, v) => s + v, 0),
      facets: { model: "gpt-4.1", turns: 4, error: false },
      answers: {
        q1: { answer, counts, confidence, status: "completed" },
      },
    },
    "users",
  );

const renderTable = (records) =>
  render(
    <ThemeProvider theme={theme}>
      <AskRowsTable
        records={records}
        questions={[QUESTION]}
        unit="users"
        onOpen={vi.fn()}
        total={records.length}
        onExport={vi.fn()}
      />
    </ThemeProvider>,
  );

const strings = (value) =>
  typeof value === "string"
    ? [value]
    : value && typeof value === "object"
      ? Object.values(value).flatMap(strings)
      : [];

describe("Ask AI run page names no internal model", () => {
  it("marks a low-confidence answer as the AI being unsure", () => {
    renderTable([user("cust_ana", "No", { No: 4, Yes: 1 }, 0.3)]);
    const [row] = screen.getAllByRole("row").slice(1);
    expect(within(row).queryByLabelText(/^The AI was unsure/)).not.toBeNull();
    expect(row.innerHTML).not.toMatch(/\bJev\b/);
  });

  it("keeps the Instant eval upgrade gate free of the internal name", () => {
    for (const text of strings(FEATURES.instantEval)) {
      expect(text).not.toMatch(/\bJev\b/);
    }
  });
});
