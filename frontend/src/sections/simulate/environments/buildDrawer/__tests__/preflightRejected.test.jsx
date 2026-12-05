import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { PreflightRow } from "../forms/formBits";

const requirement = (name) => ({
  environment_name: name,
  purpose: "provider key",
  required: true,
  status: "configured",
});

const rowOf = (name) => screen.getByText(name).parentElement.parentElement;

describe("PreflightRow rejected keys", () => {
  it("marks only the keys the server names as rejected", () => {
    render(
      <PreflightRow
        build={{
          status: "done",
          readyToSubmit: false,
          result: {
            rejected: ["VAPI_API_KEY"],
            credentials: {
              requirements: [
                requirement("OPENAI_API_KEY"),
                requirement("VAPI_API_KEY"),
              ],
              probe: [
                {
                  provider: "openai",
                  label: "OpenAI",
                  aliases: ["OPENAI_API_KEY"],
                  ok: false,
                  retryable: false,
                  rejected: false,
                  message: "OpenAI answered 404",
                },
              ],
            },
          },
        }}
        onRun={vi.fn()}
      />,
    );

    expect(within(rowOf("OPENAI_API_KEY")).getByText("Provided")).toBeVisible();
    expect(within(rowOf("VAPI_API_KEY")).getByText("Rejected")).toBeVisible();
  });
});
