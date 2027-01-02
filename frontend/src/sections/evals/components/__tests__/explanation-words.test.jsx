import React from "react";
import { expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";

import EvalResultDisplay from "../EvalResultDisplay";

it("breaks the lines of an explanation between words", () => {
  const reason = "The answer names the wrong city and should say Paris.";
  render(
    <EvalResultDisplay
      result={{ output: "Failed", reason }}
      isRunning={false}
    />,
  );
  const text = screen.getByText(reason);
  expect(text).not.toHaveStyle({ "word-break": "break-all" });
  // An address without spaces still stays inside the box.
  expect(text).toHaveStyle({ "overflow-wrap": "anywhere" });
});
