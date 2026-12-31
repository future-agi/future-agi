// N5e23a8 / C1384: Your code (SdkDoorPanel & YourCodeRunnerPanel) sets
// INPUT_COLUMN from the dataset's Input-role column instead of defaulting to
// "input", and offers `Download sample_rows.jsonl` when the dataset has rows.
import React from "react";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SdkDoorPanel from "../SdkDoorPanel";
import YourCodeRunnerPanel from "../YourCodeRunnerPanel";
import * as ScriptBlockMod from "../ScriptBlock";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const SAMPLE = {
  columns: [
    { id: "c-q", name: "question", role: "input" },
    { id: "c-e", name: "expected", role: "expected" },
  ],
  rows: [
    {
      row_id: "r-1",
      "c-q": { cell_value: "How do I reset my password?" },
      "c-e": { cell_value: "Click Forgot password." },
    },
    {
      row_id: "r-2",
      "c-q": { cell_value: "Where is my invoice?" },
      "c-e": { cell_value: "Under Billing > Invoices." },
    },
  ],
};

const CTX = {
  dataset: {
    id: "ds-1",
    name: "qa-fx25-csv",
    inputColumn: "question",
    sample: SAMPLE,
  },
  experimentId: "exp-1",
  runLabel: "#1A",
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Your code dry-run sample_rows.jsonl & Input-role column mapping", () => {
  it("SdkDoorPanel fills INPUT_COLUMN from the dataset's input column and downloads sample_rows.jsonl", () => {
    const dlSpy = vi
      .spyOn(ScriptBlockMod, "downloadText")
      .mockImplementation(() => {});

    render(<SdkDoorPanel door="code" context={CTX} />);
    fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
    fireEvent.click(screen.getByTestId("sdk-door-standalone-toggle"));

    // the short snippet and the full script read the same column
    ["sdk-door-script", "sdk-door-standalone-script"].forEach((id) => {
      const pyScript = screen.getByTestId(id).textContent;
      expect(pyScript).toContain('INPUT_COLUMN = "question"');
      expect(pyScript).not.toContain('INPUT_COLUMN = "input"');
    });

    const btn = screen.getByTestId("download-sample-rows");
    expect(btn).toBeEnabled();
    expect(btn).toHaveTextContent("Download sample_rows.jsonl (2 rows)");

    fireEvent.click(btn);
    expect(dlSpy).toHaveBeenCalledTimes(1);
    const [fileName, content, mime] = dlSpy.mock.calls[0];
    expect(fileName).toBe("sample_rows.jsonl");
    expect(mime).toBe("application/jsonl");
    const parsed = content
      .trim()
      .split("\n")
      .map((line) => JSON.parse(line));
    expect(parsed).toEqual([
      {
        id: "r-1",
        question: "How do I reset my password?",
        expected: "Click Forgot password.",
      },
      {
        id: "r-2",
        question: "Where is my invoice?",
        expected: "Under Billing > Invoices.",
      },
    ]);

    fireEvent.click(screen.getByTestId("sdk-door-lang-typescript"));
    ["sdk-door-script", "sdk-door-standalone-script"].forEach((id) =>
      expect(screen.getByTestId(id).textContent).toContain(
        'const INPUT_COLUMN = "question";',
      ),
    );
  });

  it("YourCodeRunnerPanel infers INPUT_COLUMN from Input-role columns and downloads sample_rows.jsonl", () => {
    const dlSpy = vi
      .spyOn(ScriptBlockMod, "downloadText")
      .mockImplementation(() => {});

    render(
      <YourCodeRunnerPanel
        context={{
          ...CTX,
          dataset: { id: "ds-1", name: "qa-fx25-csv", sample: SAMPLE },
        }}
      />,
    );

    fireEvent.click(screen.getByTestId("your-code-way-sdk"));
    fireEvent.click(screen.getByTestId("your-code-standalone-toggle"));
    ["your-code-script", "your-code-runner-file"].forEach((id) =>
      expect(screen.getByTestId(id).textContent).toContain(
        'INPUT_COLUMN = "question"',
      ),
    );

    const btn = screen.getByTestId("download-sample-rows");
    expect(btn).toBeEnabled();
    fireEvent.click(btn);
    expect(dlSpy).toHaveBeenCalledWith(
      "sample_rows.jsonl",
      expect.stringContaining("How do I reset my password?"),
      "application/jsonl",
    );
  });
});
