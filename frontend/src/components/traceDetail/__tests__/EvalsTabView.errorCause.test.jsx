import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const SANDBOX_SENTENCE =
  "Code evaluations need the code sandbox, which is not running on this install. Open Setup checks to see what to fix.";

const errored = {
  id: "row-1",
  eval_name: "is_json",
  output_type: "Pass/Fail",
  result: "ERROR",
  error: true,
  status: "errored",
  spanId: "span-1",
};

const renderRow = (overrides) =>
  render(<EvalsTabView evals={[{ ...errored, ...overrides }]} />);

describe("Evals tab error cause", () => {
  it.each([
    "EXECUTOR_UNREACHABLE",
    "API_TOKEN_UNSET",
    "API_TOKEN_SHORT",
    "API_TOKEN_REFUSED",
    "SANDBOX_UNAVAILABLE",
    "NODE_UNAVAILABLE",
  ])("names the code sandbox and links Setup checks for %s", (errorCode) => {
    renderRow({
      error_code: errorCode,
      error_message:
        "Error during evaluation: Code executor unavailable: the code-executor service could not be reached",
    });

    const cause = screen.getByTestId("eval-error-cause");
    expect(cause).toHaveTextContent(SANDBOX_SENTENCE);
    const link = within(cause).getByRole("link", {
      name: "Open Setup checks",
    });
    expect(link).toHaveAttribute("href", "/setup");
  });

  it("shows another error's own message without a Setup checks link", () => {
    renderRow({
      error_code: null,
      error_message: "Error during evaluation: the judge model timed out",
    });

    const cause = screen.getByTestId("eval-error-cause");
    expect(cause).toHaveTextContent(
      "Error during evaluation: the judge model timed out",
    );
    expect(cause).not.toHaveTextContent(/code sandbox/);
    expect(within(cause).queryByRole("link")).not.toBeInTheDocument();
  });

  it("falls back to the explanation when the row has no error message", () => {
    renderRow({ explanation: "Error during evaluation: engine down" });

    expect(screen.getByTestId("eval-error-cause")).toHaveTextContent(
      "Error during evaluation: engine down",
    );
  });

  it("never leaves an errored row with a bare Error", () => {
    renderRow({});

    expect(screen.getByTestId("eval-error-cause")).toHaveTextContent(
      "This evaluation failed without giving a reason.",
    );
  });

  it("adds no error line to a row that did not error", () => {
    renderRow({ error: false, status: "completed", result: true, score: 100 });

    expect(screen.queryByTestId("eval-error-cause")).not.toBeInTheDocument();
  });

  it("adds no error line to a skipped row", () => {
    renderRow({ skipped: true, skipped_reason: "No input mapped" });

    expect(screen.queryByTestId("eval-error-cause")).not.toBeInTheDocument();
  });
});
