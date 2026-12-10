import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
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
    <FormCard
      build={buildOf(result)}
      scenarioCount="5"
      onScenarioCount={vi.fn()}
      canRun
      onRun={vi.fn()}
    >
      <div />
    </FormCard>,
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
