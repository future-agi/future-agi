import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { FormCard } from "../forms/formBits";
import { keyGate } from "../../panels/keyGate";

vi.mock("../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));

const openai = (flags) => ({
  provider: "openai",
  label: "OpenAI",
  aliases: ["OPENAI_API_KEY"],
  ok: false,
  ...flags,
});

const report = ({
  ready = false,
  checks = [],
  requirements = [],
  probe = [],
}) => ({
  ready_to_submit: ready,
  checks: [{ id: "source", status: "passed" }, ...checks],
  credentials: {
    scanned_files: 1,
    detected_connectors: [],
    requirements,
    probe,
    credential_choices: [],
  },
});

const buildOf = (result) => {
  const keys = keyGate(result);
  const ready = result.ready_to_submit === true;
  return {
    status: "done",
    result,
    error: null,
    keys,
    canCommit: keys.proceed,
    readyToSubmit: keys.proceed && ready,
    committing: false,
    parallelism: 1,
    parallelismInput: "1",
    parallelismEnabled: true,
    setParallelism: vi.fn(),
    commitBuild: vi.fn(),
    valuesToFix: [],
    agentValuesToFix: [],
    creditExhaustion: { error: null, onUpgrade: vi.fn(), onDismiss: vi.fn() },
  };
};

const renderCard = (result) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <FormCard
        build={buildOf(result)}
        scenarioCount="5"
        onScenarioCount={vi.fn()}
        canRun
        onRun={vi.fn()}
      >
        <div />
      </FormCard>
    </QueryClientProvider>,
  );

const buildButton = () =>
  screen.getByRole("button", { name: /Connect and build environment/ });

describe("FormCard key gate", () => {
  it("keeps the build off and names the missing key", () => {
    renderCard(
      report({
        checks: [
          {
            id: "credentials_present",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        requirements: [
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "missing",
            message:
              "OpenAI key for the agent's LLM is missing. Add it to connect and build.",
          },
        ],
      }),
    );

    expect(buildButton()).toBeDisabled();
    expect(
      screen.getByText(
        "Add the required keys to connect and build: OPENAI_API_KEY",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "OpenAI key for the agent's LLM is missing. Add it to connect and build.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Re-run/ })).toBeEnabled();
  });

  it("keeps the build off and says the provider rejected the key", () => {
    renderCard(
      report({
        checks: [
          {
            id: "credentials_valid",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        requirements: [
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "configured",
          },
        ],
        probe: [openai({ rejected: true })],
      }),
    );

    expect(buildButton()).toBeDisabled();
    expect(
      screen.getByText("OpenAI rejected OPENAI_API_KEY. Paste a new value."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("OpenAI rejected this key. Paste a new value."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Re-run/ })).toBeEnabled();
  });

  it("lets the build go ahead with a warning when a key could not be checked", () => {
    renderCard(
      report({
        checks: [{ id: "credentials_valid", status: "failed", missing: [] }],
        probe: [openai({ retryable: true })],
      }),
    );

    expect(buildButton()).toBeEnabled();
    expect(screen.getByTestId("keys-not-checked")).toHaveTextContent(
      "Keys not checked: OPENAI_API_KEY. We couldn't verify them with the provider. You can still continue.",
    );
  });

  it("shows a key the provider could not verify as not checked", () => {
    renderCard(
      report({
        checks: [{ id: "credentials_valid", status: "failed", missing: [] }],
        probe: [
          openai({ unverified: true, message: "OpenAI could not verify" }),
        ],
      }),
    );

    expect(buildButton()).toBeEnabled();
    expect(
      within(screen.getByTestId("preflight-row")).getByText("Not checked"),
    ).toBeInTheDocument();
  });

  it("keeps the build off when a key check failed for a reason a retry won't fix", () => {
    renderCard(
      report({
        checks: [
          {
            id: "credentials_valid",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        probe: [
          openai({
            reason_code: "provider_error",
            message: "OpenAI returned HTTP 404 for OPENAI_API_KEY",
          }),
        ],
      }),
    );

    expect(buildButton()).toBeDisabled();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
    expect(
      screen.getAllByText(
        "OpenAI returned HTTP 404 for OPENAI_API_KEY. Fix the value and run preflight again.",
      ).length,
    ).toBeGreaterThan(0);
    expect(
      within(screen.getByTestId("preflight-row")).getByText("Failed"),
    ).toBeInTheDocument();
  });

  it("lets the build go ahead with no warning when every key is valid", () => {
    renderCard(report({ ready: true, probe: [openai({ ok: true })] }));

    expect(buildButton()).toBeEnabled();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
  });

  it("keeps the build off when one key is missing and another was not checked", () => {
    renderCard(
      report({
        checks: [
          {
            id: "credentials_present",
            status: "failed",
            missing: ["DEEPGRAM_API_KEY"],
          },
          { id: "credentials_valid", status: "failed", missing: [] },
        ],
        probe: [openai({ retryable: true })],
      }),
    );

    expect(buildButton()).toBeDisabled();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
  });
});

describe("FormCard values to fix", () => {
  const REFUSED = [
    { name: "OPENAI_API_KEY", reason: "rejected", kind: "value" },
  ];

  const refusedBuild = (overrides = {}) => ({
    ...buildOf(report({ ready: true })),
    canCommit: false,
    readyToSubmit: false,
    valuesRefusedAtBuild: true,
    valuesToFix: REFUSED,
    updateValues: vi.fn(),
    agentKeysSaved: vi.fn(),
    keysAgentId: null,
    ...overrides,
  });

  const renderWith = (build, props = {}) =>
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <FormCard
          build={build}
          scenarioCount="5"
          onScenarioCount={vi.fn()}
          canRun
          onRun={vi.fn()}
          {...props}
        >
          <div />
        </FormCard>
      </QueryClientProvider>,
    );

  const footer = () => within(screen.getByTestId("form-footer"));

  it("points at the highlighted fields and opens no second form when values are inline", () => {
    renderWith(refusedBuild(), { valuesInline: true });

    expect(
      footer().getByText(
        "Update the highlighted values above, then run preflight again",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("values-to-update")).toBeNull();
    expect(buildButton()).toBeDisabled();
  });

  it("keeps its own form and the old hint when values are not inline", () => {
    renderWith(refusedBuild());

    expect(
      footer().getByText("Update the values above to continue"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("values-to-update")).toBeInTheDocument();
  });

  it("keeps the old hint while the agent's own values need fixing", () => {
    renderWith(refusedBuild({ agentValuesToFix: REFUSED }), {
      valuesInline: true,
    });

    expect(
      footer().getByText("Update the values above to continue"),
    ).toBeInTheDocument();
  });
});
