import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import GuardrailTestTab from "../GuardrailTestTab";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

const PASSED = {
  status_code: 200,
  body: { choices: [{ message: { content: "Paris." } }] },
  guardrail_headers: { "X-Agentcc-Request-Id": "req-pass" },
  model: "gpt-4o-mini",
  blocked: false,
  warned: false,
  guardrail_action: null,
  triggered_checks: [],
};

// Local-time constructor: the test does not depend on the runner's zone.
const RAN_AT = new Date(2026, 10, 22, 6, 41, 5);

describe("Guardrails > Test, G2b: the history's Time is a ruled event time", () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
    get.mockImplementation((url) =>
      url.endsWith("/providers/")
        ? Promise.resolve({
            data: {
              result: {
                providers: [
                  { id: "team-openai", models: ["gpt-4o-mini"], pushed: true },
                ],
              },
            },
          })
        : Promise.resolve({
            data: { result: { guardrail_pipeline: { enabled: true } } },
          }),
    );
    post.mockResolvedValue({ data: { result: PASSED } });
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(RAN_AT);
  });
  afterEach(() => vi.useRealTimers());

  it("shows when each test ran as <time> 06:41 AM with the full timestamp as title, never a relative age", async () => {
    const user = userEvent.setup();
    renderPage(<GuardrailTestTab gatewayId="gw-1" />);
    await user.type(screen.getByLabelText(/^Prompt/), "What is the capital?");
    const select = await screen.findByRole("combobox", { name: /^Model/ });
    await waitFor(() =>
      expect(select).not.toHaveAttribute("aria-disabled", "true"),
    );
    await user.click(select);
    await user.click(
      await screen.findByRole("option", {
        name: "team-openai/gpt-4o-mini",
        exact: true,
      }),
    );
    await user.click(screen.getByRole("button", { name: "Run test" }));
    await screen.findAllByText("Passed (200)");

    const history = screen.getByRole("region", { name: "Recent tests" });
    const row = within(history).getAllByRole("row")[1];
    const time = row.querySelector("time");
    expect(time).not.toBeNull();
    expect(time).toHaveTextContent("06:41 AM");
    expect(time).toHaveAttribute("datetime", RAN_AT.toISOString());
    expect(time.getAttribute("title")).toMatch(/Nov 22, 2026, 06:41:05 AM/);
    expect(history.textContent).not.toMatch(/ago|just now/i);
    // The old toLocaleTimeString shape ("6:41:05 AM") is gone.
    expect(history.textContent).not.toMatch(/6:41:05/);
  });
});
