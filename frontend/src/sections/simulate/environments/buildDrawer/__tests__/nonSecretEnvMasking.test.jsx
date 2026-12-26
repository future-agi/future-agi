import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { isPersistableEnvEntry, isSecretEnvName } from "../buildDraft";
import RefusedValuesForm from "../forms/RefusedValuesForm";
import { valuesFromPreflight } from "../forms/refusedValues";

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({
      mutate: vi.fn(),
      isPending: false,
      isError: false,
    }),
  }),
);

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: () => ({ data: undefined, refetch: vi.fn() }),
  useChangeVersion: () => ({ mutate: vi.fn(), isPending: false }),
}));

describe("non-secret environment and agent values stay unmasked", () => {
  it("treats model names and base URLs as non-secret while keeping credentials secret", () => {
    expect(isSecretEnvName("LIVE_MODEL")).toBe(false);
    expect(isSecretEnvName("OPENAI_BASE_URL")).toBe(false);
    expect(isSecretEnvName("ANTHROPIC_BASE_URL")).toBe(false);
    expect(isSecretEnvName("FI_PROJECT_NAME")).toBe(false);

    expect(isSecretEnvName("OPENAI_API_KEY")).toBe(true);
    expect(isSecretEnvName("SEARCH_TOKEN")).toBe(true);
    expect(isSecretEnvName("APP_SECRET")).toBe(true);
    expect(isSecretEnvName("DATABASE_URL")).toBe(true);
    expect(isSecretEnvName("GITHUB_PAT")).toBe(true);

    expect(
      isPersistableEnvEntry(
        "OPENAI_BASE_URL",
        "https://user:pass@proxy.internal/v1",
      ),
    ).toBe(false);
  });

  it("renders non-secret rows as text and secret rows as password in RefusedValuesForm", () => {
    const rows = valuesFromPreflight({
      ready_to_submit: false,
      rejected: ["OPENAI_API_KEY", "OPENAI_BASE_URL"],
      checks: [
        {
          id: "credentials_present",
          status: "failed",
          missing: ["LIVE_MODEL", "FI_PROJECT_NAME", "DATABASE_URL"],
        },
      ],
    });

    render(
      <RefusedValuesForm
        build={{
          status: "done",
          committing: false,
          valuesToFix: rows,
          agentValuesToFix: [],
          keysAgentId: null,
          updateValues: vi.fn(),
          agentKeysSaved: vi.fn(),
        }}
        canEdit
      />,
    );

    expect(screen.getByLabelText("LIVE_MODEL")).toHaveAttribute("type", "text");
    expect(screen.getByLabelText("OPENAI_BASE_URL")).toHaveAttribute(
      "type",
      "text",
    );
    expect(screen.getByLabelText("FI_PROJECT_NAME")).toHaveAttribute(
      "type",
      "text",
    );
    expect(screen.getByLabelText("OPENAI_API_KEY")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.getByLabelText("DATABASE_URL")).toHaveAttribute(
      "type",
      "password",
    );
  });
});
