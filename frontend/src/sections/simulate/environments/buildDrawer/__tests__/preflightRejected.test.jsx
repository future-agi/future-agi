import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { PreflightRow } from "../forms/formBits";
import { PREFLIGHT_FIELD } from "../../panels/preflightChecks";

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

  it("names a check the server failed when the credentials are fine", () => {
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
                  ok: true,
                  message: "OpenAI accepted the key",
                },
              ],
            },
            checks: [
              {
                id: "packaging",
                label: "Source is buildable",
                status: "failed",
                detail: "No start command found",
                fix: "Add a start command, then run preflight again",
              },
            ],
          },
        }}
        onRun={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Needs attention: Source is buildable"),
    ).toBeVisible();
    expect(screen.getByText("Source is buildable")).toBeVisible();
    expect(
      screen.getByText("Add a start command, then run preflight again"),
    ).toBeVisible();
    expect(screen.queryByText(/check(s)? failed/)).not.toBeInTheDocument();
  });

  it("takes the user to the key the provider rejected", () => {
    Element.prototype.scrollIntoView = vi.fn();
    const message = "Vapi rejected VAPI_API_KEY (HTTP 401)";
    render(
      <>
        <input id={PREFLIGHT_FIELD.key} aria-label="Vapi API key" />
        <PreflightRow
          build={{
            status: "done",
            readyToSubmit: false,
            result: {
              credentials: {
                requirements: [],
                probe: [
                  {
                    provider: "vapi",
                    label: "Vapi",
                    aliases: ["VAPI_API_KEY"],
                    ok: false,
                    message,
                  },
                ],
              },
              checks: [
                {
                  id: "credentials_valid",
                  label: "Credentials accepted by provider",
                  status: "failed",
                  detail: message,
                  missing: ["VAPI_API_KEY"],
                  fix: "Replace VAPI_API_KEY with a value the provider accepts",
                },
              ],
            },
          }}
          onRun={vi.fn()}
        />
      </>,
    );

    fireEvent.click(
      screen.getByRole("button", {
        name: "Needs attention: 1 of 1 check failed",
      }),
    );
    expect(screen.getByLabelText("Vapi API key")).toHaveFocus();
    expect(screen.getByRole("button", { name: "Vapi" })).toBeVisible();
  });
});
