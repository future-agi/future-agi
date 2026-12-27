import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { AnnotationForm } from "../SessionAnnotations";

afterEach(() => vi.restoreAllMocks());

it("stays in the session after a double click on Annotate", () => {
  const now = vi.spyOn(Date, "now").mockReturnValue(1000);
  const onNext = vi.fn();
  render(
    <AnnotationForm
      sessionId="session-1"
      labels={[]}
      answers={{ state: "ready", answerOf: () => null }}
      hasNext
      onNext={onNext}
      onClose={() => {}}
      onAddLabel={() => {}}
    />,
  );
  // Next session stands where Annotate did.
  const next = screen.getByRole("button", { name: "Next session" });
  now.mockReturnValue(1200);
  fireEvent.click(next, { detail: 2 });
  expect(onNext).not.toHaveBeenCalled();
  fireEvent.click(next, { detail: 1 });
  expect(onNext).toHaveBeenCalledTimes(1);
  // Later on two quick presses go on by two.
  now.mockReturnValue(5000);
  fireEvent.click(next, { detail: 2 });
  expect(onNext).toHaveBeenCalledTimes(2);
});
