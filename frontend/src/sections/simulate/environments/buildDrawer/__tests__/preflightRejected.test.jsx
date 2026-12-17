import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import {
  hasBlockingPreflightCheck,
  normalizePreflightResult,
} from "src/api/simulate-environments/useRuntimePreflight";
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

  it("renders static checks ordered blockers -> warnings -> pass with path:line evidence, elapsed_ms, and treats block as not ready", async () => {
    const user = userEvent.setup();
    const onSelectSubfolder = vi.fn();
    const result = {
      ready_to_submit: true,
      elapsed_ms: 420,
      source: {
        candidates: ["agents/support", "agents/billing"],
      },
      checks: [
        {
          id: "outbound_dialer",
          label: "Outbound dialer",
          status: "skipped",
          detail: "Only a phone target is dialled by the platform.",
        },
        {
          id: "source.language",
          label: "Language",
          status: "pass",
          detail: "Python 3.12 detected.",
        },
        {
          id: "source.env_reads",
          label: "Environment variables",
          status: "warn",
          reason_code: "env_vars_detected",
          evidence: [{ path: "trip_planner/tools.py", line: 18 }],
        },
        {
          id: "source.secret_in_repo",
          label: "Committed secrets",
          status: "block",
          reason_code: "secret_in_repo",
          attribution: "user_actionable",
          evidence: [{ path: "app/config.py", line: 12 }],
        },
      ],
    };

    expect(hasBlockingPreflightCheck(result)).toBe(true);
    expect(normalizePreflightResult(result).ready_to_submit).toBe(false);

    const { container } = render(
      <PreflightRow
        build={{
          status: "done",
          readyToSubmit: true,
          result,
        }}
        onRun={vi.fn()}
        onSelectSubfolder={onSelectSubfolder}
      />,
    );

    // Block overrides readyToSubmit so Ready to build is never shown.
    expect(screen.queryByText("Ready to build")).toBeNull();
    expect(
      screen.getByText("Needs attention: 1 of 4 checks failed"),
    ).toBeVisible();

    // Order is strictly block -> warn -> pass -> skipped, and skipped never shows Pass.
    const rows = Array.from(
      container.querySelectorAll("[data-preflight-status]"),
    );
    expect(rows.map((el) => el.getAttribute("data-preflight-status"))).toEqual([
      "block",
      "warn",
      "pass",
      "skipped",
    ]);
    expect(within(rowOf("Outbound dialer")).getByText("Skipped")).toBeVisible();

    // Monospace path:line evidence and reason_code copy render.
    expect(screen.getByText("app/config.py:12")).toBeVisible();
    expect(screen.getByText("trip_planner/tools.py:18")).toBeVisible();
    expect(
      screen.getByText(
        "A secret-looking value is committed in this repository. Remove it and rotate the key.",
      ),
    ).toBeVisible();
    expect(screen.getByTestId("preflight-elapsed")).toHaveTextContent(
      "Checked in 420 ms",
    );
    expect(screen.getByTestId("supported-agents-helper")).toHaveTextContent(
      "Supported agents",
    );

    // Subfolder candidate picker calls onSelectSubfolder.
    await user.click(screen.getByRole("button", { name: "agents/billing" }));
    expect(onSelectSubfolder).toHaveBeenCalledWith("agents/billing");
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

  it("exempts credentials_present from reason_code keep-rule when requirement rows are shown", () => {
    render(
      <PreflightRow
        build={{
          status: "done",
          readyToSubmit: false,
          result: {
            ready_to_submit: true,
            verdict: "warn",
            credentials: {
              scanned_files: 3,
              detected_connectors: [],
              requirements: [
                {
                  environment_name: "OPENAI_API_KEY",
                  purpose: "OpenAI key",
                  required: true,
                  status: "missing",
                },
              ],
              credential_choices: [],
              probe: [],
            },
            checks: [
              {
                id: "credentials_present",
                label: "Required credentials",
                status: "warn",
                detail: "OPENAI_API_KEY is missing",
                missing: ["OPENAI_API_KEY"],
                reason_code: "missing_env_values",
              },
            ],
          },
        }}
        onRun={vi.fn()}
        readyTitle="Ready to connect"
      />,
    );

    expect(screen.queryByText("Ready to connect")).toBeNull();
    expect(screen.queryByText("Required credentials")).toBeNull();
    expect(screen.getByText("Add 1 required key to continue")).toBeVisible();
    expect(within(rowOf("OPENAI_API_KEY")).getByText("Missing")).toBeVisible();
  });
});
