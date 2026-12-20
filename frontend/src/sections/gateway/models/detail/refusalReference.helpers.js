import { expect, vi } from "vitest";
import { within } from "@testing-library/react";

// A request id and the dispatch result are not content (A6): they stay off the
// screen and are copied through the Copy reference action. The action is the
// only button in a refusal, so there is still no replay or billing switch.
export function expectOnlyReferenceAction(alert) {
  expect(
    within(alert)
      .queryAllByRole("button")
      .map((node) => node.textContent),
  ).toEqual(["Copy reference"]);
}

export function expectReferenceBehindAction(alert, requestId, dispatched) {
  expect(alert).not.toHaveTextContent(/Gateway dispatch|Request ID/);
  expect(alert).not.toHaveTextContent(requestId);
  const writeText = vi.fn().mockResolvedValue();
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  within(alert).getByRole("button", { name: "Copy reference" }).click();
  expect(writeText).toHaveBeenCalledWith(
    `Request ID: ${requestId}\nGateway dispatch: ${dispatched}`,
  );
}
