import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import BuildStoppedStrip from "../BuildStoppedStrip";
import {
  keptLine,
  phaseRows,
  stepOfStage,
  stopCase,
  stopSentence,
  stoppedStep,
} from "../buildSteps";

const { mockRetryMutate, mockResumeMutate, mockUploadMutate, mockSnackbar } =
  vi.hoisted(() => ({
    mockRetryMutate: vi.fn(),
    mockResumeMutate: vi.fn(),
    mockUploadMutate: vi.fn(),
    mockSnackbar: vi.fn(),
  }));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockSnackbar(...args),
}));

vi.mock("src/api/simulate-environments/retryBuild", () => ({
  useRetryBuild: () => ({ mutate: mockRetryMutate, isPending: false }),
  useResumeBuild: () => ({ mutate: mockResumeMutate, isPending: false }),
}));

vi.mock("src/api/simulate-environments/environments", () => ({
  useUploadSecretFile: () => ({ mutate: mockUploadMutate, isPending: false }),
}));

vi.mock("../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));

function renderWithQuery(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

describe("buildSteps multi-stage resume and code-issue helpers", () => {
  it("resolves stoppedStep for awaiting_user_input from input_request.failed_stage", () => {
    const step = stoppedStep({
      state: "parked",
      stage: "awaiting_user_input",
      input_request: {
        failed_stage: "validating_environment",
        resume_stage: "validation",
        summary: "Provide STRIPE_API_KEY",
      },
    });
    expect(step.stage).toBe("validating_environment");
    expect(step.label).toBe("Validating environment");
  });

  it("marks completed phases as Kept for mid-pipeline resume stages", () => {
    const step = stepOfStage("validating_environment");
    const rows = phaseRows(step, {
      stopped: true,
      pausedForInput: true,
      retryFrom: "validation",
      readsAgent: true,
      counts: { tools: 2, tables: 1 },
    });
    expect(rows.find((r) => r.id === "agent").note).toBe("Kept");
    expect(rows.find((r) => r.id === "world").note).toBe(
      "Kept · 2 tools · 1 table",
    );
    expect(rows.find((r) => r.id === "scenarios").note).toContain(
      "Waiting for input at Validating environment",
    );
  });

  it("produces stage-specific keptLine copy for world, scenarios, validation, and checks", () => {
    const step = stepOfStage("validating_environment");
    expect(keptLine(step, {}, { retryFrom: "world" })).toContain(
      "world generation",
    );
    expect(keptLine(step, { tables: 3 }, { retryFrom: "scenarios" })).toContain(
      "scenario generation",
    );
    expect(
      keptLine(step, { scenarios: 4 }, { retryFrom: "validation" }),
    ).toContain("4 scenarios are kept");
  });

  it("classifies agent_code failures distinctly from missing input", () => {
    const step = stepOfStage("validating_environment");
    const status = {
      stage: "failed",
      failure_summary: {
        owner: "agent_code",
        title: "Your agent crashed during startup",
        message: "Your agent code is missing a Python dependency.",
      },
    };
    expect(stopCase(status, step)).toBe("agentCode");
    expect(stopSentence(status, step)).toBe(
      "Your agent code is missing a Python dependency.",
    );
    expect(
      stopSentence(
        {
          stage: "failed",
          failure_summary: {
            owner: "agent_code",
            title: "Your agent crashed during startup",
          },
        },
        step,
      ),
    ).toBe("Your agent crashed during startup");
  });

  it("distinguishes awaiting_user_input from design approval parked state", () => {
    const step = stepOfStage("validating_environment");
    expect(
      stopCase(
        { state: "parked", stage: "awaiting_user_input" },
        step,
      ),
    ).toBe("needsInput");
    expect(
      stopCase(
        { state: "parked", stage: "awaiting_approval" },
        step,
      ),
    ).not.toBe("needsInput");
    expect(
      stoppedStep({ state: "parked", stage: "awaiting_approval" }),
    ).toBeNull();
    expect(
      stopCase(
        {
          stage: "failed",
          input_request: { summary: "stale request" },
          failure: { domain: "infrastructure" },
        },
        step,
      ),
    ).toBe("ours");
  });
});

describe("BuildStoppedStrip missing-input recovery and code-issue display", () => {
  beforeEach(() => {
    mockRetryMutate.mockReset();
    mockResumeMutate.mockReset();
    mockUploadMutate.mockReset();
    mockSnackbar.mockReset();
  });

  it("says which required input is missing and moves to it", async () => {
    renderWithQuery(
      <BuildStoppedStrip
        envId="env-123"
        status={{
          state: "parked",
          stage: "awaiting_user_input",
          retry_from: "validation",
          input_request: {
            resume_stage: "validation",
            summary: "Provide the missing values.",
            fields: [
              {
                key: "TENANT_REGION",
                kind: "env_var",
                label: "Tenant region",
                required: true,
              },
              {
                key: "PLAN",
                kind: "choice",
                label: "Plan",
                required: true,
                options: [
                  { value: "basic", label: "Basic" },
                  { value: "pro", label: "Pro" },
                ],
              },
            ],
          },
        }}
        step={stepOfStage("validating_environment")}
        readsAgent
      />,
    );
    const region = screen.getByTestId("missing-input-field-TENANT_REGION");
    const resume = screen.getByRole("button", {
      name: /Validate & resume from validation/i,
    });

    fireEvent.click(resume);
    expect(await screen.findByText("Tenant region is required.")).toBeVisible();
    expect(screen.getByText("Plan is required.")).toBeVisible();
    expect(region).toHaveFocus();

    fireEvent.change(region, { target: { value: "us-east" } });
    fireEvent.click(resume);
    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "Basic" })).toHaveFocus(),
    );
    expect(mockResumeMutate).not.toHaveBeenCalled();
  });

  it("renders inline missing-input form, submits to resume, and surfaces 422 field errors", async () => {
    const status = {
      state: "parked",
      stage: "awaiting_user_input",
      retry_from: "validation",
      input_request: {
        reason_code: "target_runtime_configuration_missing",
        failed_stage: "validating_environment",
        resume_stage: "validation",
        summary: "Provide OPENAI_API_KEY and TENANT_REGION to resume.",
        fields: [
          {
            key: "OPENAI_API_KEY",
            kind: "secret",
            label: "OpenAI API key",
            description: "Required by agent process.",
            required: true,
            sensitive: true,
          },
          {
            key: "TENANT_REGION",
            kind: "env_var",
            label: "Tenant region",
            required: true,
            sensitive: false,
          },
        ],
      },
    };

    mockResumeMutate.mockImplementationOnce((_payload, opts) => {
      opts.onError({
        statusCode: 422,
        error: "build_input_invalid",
        message: "One or more credentials failed validation.",
        retryable: false,
        field_errors: {
          OPENAI_API_KEY: "OpenAI rejected OPENAI_API_KEY (HTTP 401).",
        },
        probes: [
          {
            provider: "openai",
            aliases: ["OPENAI_API_KEY"],
            ok: false,
            message: "OpenAI rejected OPENAI_API_KEY (HTTP 401).",
          },
        ],
      });
    });

    renderWithQuery(
      <BuildStoppedStrip
        envId="env-123"
        status={status}
        step={stepOfStage("validating_environment")}
        readsAgent
      />,
    );

    expect(screen.getByTestId("build-missing-input-form")).toBeTruthy();
    expect(screen.getByText("Needs input")).toBeTruthy();

    fireEvent.change(screen.getByTestId("missing-input-field-OPENAI_API_KEY"), {
      target: { value: "sk-bad-key" },
    });
    fireEvent.change(screen.getByTestId("missing-input-field-TENANT_REGION"), {
      target: { value: "us-east" },
    });

    fireEvent.click(
      screen.getByRole("button", { name: /Validate & resume from validation/i }),
    );

    await waitFor(() => {
      expect(mockResumeMutate).toHaveBeenCalledWith(
        {
          secret_values: { OPENAI_API_KEY: "sk-bad-key" },
          env_values: { TENANT_REGION: "us-east" },
          secret_files: {},
          agent_config: {},
          answers: {},
        },
        expect.any(Object),
      );
    });

    expect(
      screen
        .getByTestId("missing-input-field-OPENAI_API_KEY")
        .getAttribute("aria-invalid"),
    ).toBe("true");
    expect(
      screen.getAllByText("OpenAI rejected OPENAI_API_KEY (HTTP 401).").length,
    ).toBeGreaterThanOrEqual(2);
  });

  it("reads flat HostedHarnessError.as_dict() 422 field_errors and probes (highlighting matched fields and rendering unmatched errors and probes)", async () => {
    const status = {
      state: "parked",
      stage: "awaiting_user_input",
      retry_from: "validation",
      input_request: {
        reason_code: "target_runtime_configuration_missing",
        failed_stage: "validating_environment",
        resume_stage: "validation",
        summary: "Provide OPENAI_API_KEY to resume.",
        fields: [
          {
            key: "OPENAI_API_KEY",
            kind: "secret",
            label: "OpenAI API key",
            required: true,
            sensitive: true,
          },
        ],
      },
    };

    mockResumeMutate.mockImplementationOnce((_payload, opts) => {
      opts.onError({
        statusCode: 422,
        error: "build_input_invalid",
        message: "One or more credentials or connection settings failed validation.",
        retryable: false,
        field_errors: {
          OPENAI_API_KEY: "API key format is invalid.",
          SIP_OUTBOUND_TRUNK: "LiveKit trunk rejected the caller number.",
        },
        probes: [
          {
            provider: "openai",
            aliases: ["OPENAI_API_KEY"],
            ok: false,
            message: "OpenAI auth probe failed (HTTP 401).",
          },
        ],
      });
    });

    renderWithQuery(
      <BuildStoppedStrip
        envId="env-flat-422"
        status={status}
        step={stepOfStage("validating_environment")}
        readsAgent
      />,
    );

    fireEvent.change(screen.getByTestId("missing-input-field-OPENAI_API_KEY"), {
      target: { value: "sk-invalid" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: /Validate & resume from validation/i }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("OpenAI auth probe failed (HTTP 401).");
    expect(alert.textContent).toContain(
      "SIP_OUTBOUND_TRUNK: LiveKit trunk rejected the caller number.",
    );
    expect(
      screen
        .getByTestId("missing-input-field-OPENAI_API_KEY")
        .getAttribute("aria-invalid"),
    ).toBe("true");
    expect(screen.getByText("API key format is invalid.")).toBeTruthy();
  });

  it("displays unmatched server field errors in the banner instead of asking to fix highlighted fields", async () => {
    const status = {
      state: "parked",
      stage: "awaiting_user_input",
      retry_from: "validation",
      input_request: {
        reason_code: "target_runtime_configuration_missing",
        failed_stage: "validating_environment",
        resume_stage: "validation",
        summary: "Provide OPENAI_API_KEY to resume.",
        fields: [
          {
            key: "OPENAI_API_KEY",
            kind: "secret",
            label: "OpenAI API key",
            required: true,
            sensitive: true,
          },
        ],
      },
    };

    mockResumeMutate.mockImplementationOnce((_payload, opts) => {
      opts.onError({
        statusCode: 422,
        field_errors: {
          SIP_OUTBOUND_TRUNK: "LiveKit trunk rejected the caller number.",
          AGENT_ENTRYPOINT: ["Entrypoint could not be loaded."],
        },
      });
    });

    renderWithQuery(
      <BuildStoppedStrip
        envId="env-unmatched"
        status={status}
        step={stepOfStage("validating_environment")}
        readsAgent
      />,
    );

    fireEvent.change(screen.getByTestId("missing-input-field-OPENAI_API_KEY"), {
      target: { value: "sk-valid-looking" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: /Validate & resume from validation/i }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(
      "SIP_OUTBOUND_TRUNK: LiveKit trunk rejected the caller number.",
    );
    expect(alert.textContent).toContain(
      "AGENT_ENTRYPOINT: Entrypoint could not be loaded.",
    );
    expect(alert.textContent).not.toContain("highlighted fields");
  });

  it("renders flat message banner with matched field helper text and unmatched field errors when no probes fail", async () => {
    const status = {
      state: "parked",
      stage: "awaiting_user_input",
      retry_from: "validation",
      input_request: {
        reason_code: "target_runtime_configuration_missing",
        failed_stage: "validating_environment",
        resume_stage: "validation",
        summary: "Provide OPENAI_API_KEY to resume.",
        fields: [
          {
            key: "OPENAI_API_KEY",
            kind: "secret",
            label: "OpenAI API key",
            required: true,
            sensitive: true,
          },
        ],
      },
    };

    mockResumeMutate.mockImplementationOnce((_payload, opts) => {
      opts.onError({
        statusCode: 422,
        error: "build_input_validation_failed",
        message: "Validation failed.",
        retryable: false,
        field_errors: {
          OPENAI_API_KEY: "API key format is invalid.",
          HIDDEN_CONFIG: "Not allowed in plaintext.",
        },
        probes: [],
      });
    });

    renderWithQuery(
      <BuildStoppedStrip
        envId="env-mixed"
        status={status}
        step={stepOfStage("validating_environment")}
        readsAgent
      />,
    );

    fireEvent.change(screen.getByTestId("missing-input-field-OPENAI_API_KEY"), {
      target: { value: "bad" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: /Validate & resume from validation/i }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Validation failed.");
    expect(alert.textContent).toContain(
      "HIDDEN_CONFIG: Not allowed in plaintext.",
    );
    expect(
      screen
        .getByTestId("missing-input-field-OPENAI_API_KEY")
        .getAttribute("aria-invalid"),
    ).toBe("true");
    expect(screen.getByText("API key format is invalid.")).toBeTruthy();
  });

  it("shows clear agent-code error callout, excerpt, action hint, and mid-pipeline resume button", () => {
    const status = {
      stage: "failed",
      retry_from: "scenarios",
      failure: {
        domain: "environment",
        stage: "validating_environment",
        code: "authoring_runtime_validation_failed",
        cause: "agent_exited_before_ready",
      },
      failure_summary: {
        owner: "agent_code",
        title: "Your agent crashed during startup",
        message: "Your agent code is missing a Python dependency or has a broken import.",
        evidence_excerpt:
          'File "agent/app.py", line 14\nModuleNotFoundError: No module named \'stripe\'',
        action_hint:
          "Check your agent's startup code and dependencies, push a fix, then rebuild.",
      },
    };

    renderWithQuery(
      <BuildStoppedStrip
        envId="env-456"
        status={status}
        step={stepOfStage("validating_environment")}
        readsAgent
      />,
    );

    expect(screen.getByText("Issue in your agent code")).toBeTruthy();
    expect(screen.getByTestId("build-agent-code-issue")).toBeTruthy();
    expect(
      screen.getByText(/ModuleNotFoundError: No module named 'stripe'/),
    ).toBeTruthy();
    expect(
      screen.getByText(/push a fix, then rebuild/i),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: /Resume from scenarios/i }),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: /Start over from step 1/i }),
    ).toBeTruthy();
  });

  it("shows native-addon failure summary message, excerpt, and action hint even when owner is environment", () => {
    const step = stepOfStage("validating_environment");
    const status = {
      stage: "failed",
      retry_from: "start",
      failure: {
        domain: "environment",
        stage: "validating_environment",
        code: "agent_exited_before_ready",
        cause: "agent_exited_before_ready",
      },
      failure_summary: {
        owner: "environment",
        code: "node_native_addon_unsupported",
        title: "Node.js native addon binary is not available in the sandbox",
        message:
          "A Node.js package's native binary could not be loaded. Hosted builds install packages with install scripts disabled (--ignore-scripts).",
        evidence_excerpt:
          "Error: Cannot find module 'node_modules/bcrypt/lib/binding/napi-v3/bcrypt_lib.node'",
        action_hint:
          "Upgrade to a version that ships its Linux binary inside the npm package (for example bcrypt 6 or better-sqlite3 13.2), or use a pure-JavaScript or WebAssembly alternative (such as bcryptjs or sql.js), then rebuild.",
      },
    };

    expect(stopCase(status, step)).toBe("agentConfig");
    expect(stopSentence(status, step)).toContain("--ignore-scripts");

    renderWithQuery(
      <BuildStoppedStrip
        envId="env-addon"
        status={status}
        step={step}
        readsAgent
      />,
    );

    expect(screen.getByTestId("build-agent-code-issue")).toBeTruthy();
    expect(screen.getByText(/bcrypt_lib\.node/)).toBeTruthy();
    expect(screen.getByText(/bcrypt 6 or better-sqlite3 13\.2/)).toBeTruthy();
  });
});
