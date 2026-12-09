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

describe("PreflightRow server checks", () => {
  it("lists a check the server failed, once, with its fix", () => {
    render(
      <PreflightRow
        build={{
          status: "done",
          readyToSubmit: false,
          result: {
            credentials: {
              requirements: [requirement("OPENAI_API_KEY")],
              probe: [
                {
                  provider: "openai",
                  label: "OpenAI",
                  aliases: ["OPENAI_API_KEY"],
                  ok: false,
                  message: "OpenAI answered 401",
                },
              ],
            },
            checks: [
              {
                id: "credentials_valid",
                label: "Credentials accepted by provider",
                status: "failed",
                detail: "OpenAI answered 401",
                fix: null,
              },
              {
                id: "packaging",
                label: "Source is buildable",
                status: "failed",
                detail: "No Dockerfile or start command found",
                fix: "Add a start command, then run preflight again",
              },
              {
                id: "source",
                label: "Source reachable",
                status: "passed",
                detail: "",
                fix: null,
              },
            ],
          },
        }}
        onRun={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Needs attention: 2 of 3 checks failed"),
    ).toBeVisible();
    expect(screen.getByText("Source is buildable")).toBeVisible();
    expect(
      screen.getByText("Add a start command, then run preflight again"),
    ).toBeVisible();
    expect(
      screen.queryByText("Credentials accepted by provider"),
    ).not.toBeInTheDocument();
  });
});
