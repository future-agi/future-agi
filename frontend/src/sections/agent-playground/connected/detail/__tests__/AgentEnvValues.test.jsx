import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import AgentEnvValues from "../AgentEnvValues";

const state = {};
const mutate = vi.fn();
const snackbar = vi.fn();

vi.mock("src/api/agents/agentDetail", async () => ({
  ...(await vi.importActual("src/api/agents/agentDetail")),
  useAgentVersionValues: (...args) => {
    state.asked = args;
    return state.values;
  },
  useAgentVersion: (...args) => {
    state.versionAsked = args;
    return { data: args[1] ? state.version : undefined };
  },
  useChangeVersion: () => ({ mutate, isPending: false }),
}));
vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => state.versions,
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useUploadSecretFile: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: snackbar }),
}));

const agent = { id: "agent-1", activeVersionId: "v2", activeVersionNumber: 2 };
const KEY = "ANTHROPIC_API_KEY";

const show = () =>
  render(<AgentEnvValues agentId="agent-1" agent={agent} canEdit />);

const typeKey = (value) =>
  fireEvent.change(screen.getByTestId(`agent-env-value-${KEY}`), {
    target: { value },
  });

const rejectSave = (body) =>
  act(() => mutate.mock.calls[0][1].onError({ response: { data: body } }));

beforeEach(() => {
  mutate.mockReset();
  snackbar.mockReset();
  state.versions = { data: { pages: [{ results: [] }] }, isLoading: false };
  state.version = undefined;
  state.versionAsked = undefined;
  state.values = {
    isLoading: false,
    data: {
      names: [
        { name: KEY, required: true, madeByEnvironment: false },
        { name: "DB_URL", required: false, madeByEnvironment: false },
      ],
      missingRequired: [],
      madeByEnvironment: [],
    },
  };
});

describe("AgentEnvValues", () => {
  it("lists the production version's names and marks the required one with * instead of a lock icon", () => {
    const { container } = show();

    expect(state.asked).toEqual(["agent-1", "v2"]);
    const row = screen.getByTestId(`agent-env-row-${KEY}`);
    expect(within(row).getByTestId("required-mark")).toHaveTextContent("*");
    expect(within(row).getByTestId("required-mark")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(screen.getByTestId(`agent-env-value-${KEY}`)).toHaveAttribute(
      "aria-required",
      "true",
    );
    expect(screen.getByTestId("agent-env-value-DB_URL")).toHaveAttribute(
      "aria-required",
      "false",
    );
    expect(
      container.querySelector('[data-icon*="lock"], [icon*="lock"]'),
    ).toBeNull();
    expect(screen.getByTestId(`agent-env-value-${KEY}`)).toHaveAttribute(
      "type",
      "password",
    );
    expect(
      within(screen.getByTestId("agent-env-row-DB_URL")).queryByTestId(
        "required-mark",
      ),
    ).toBeNull();
  });

  it("tells screen readers a required credential file row is required", () => {
    state.values.data.names = [
      {
        name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        required: true,
        madeByEnvironment: false,
      },
    ];
    show();

    const row = screen.getByTestId(
      "agent-env-row-GOOGLE_APPLICATION_CREDENTIALS_JSON",
    );
    expect(within(row).getByText("(required)")).toBeInTheDocument();
    expect(within(row).getByTestId("required-mark")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
  });

  it("saves a changed key as one new version", () => {
    show();
    typeKey("sk-new");
    fireEvent.click(
      screen.getByRole("button", { name: "Save as a new version" }),
    );

    expect(mutate).toHaveBeenCalledWith(
      { kind: "credentials", secret_values: { [KEY]: "sk-new" } },
      expect.any(Object),
    );
  });

  it("lists the required values still missing, as the build drawer does", () => {
    state.values.data.missingRequired = ["SUPPORT_DB_URL"];
    show();

    expect(screen.getByTestId("agent-env-required-count")).toHaveTextContent(
      "1 of 2 required set",
    );
    expect(screen.getByTestId("agent-env-missing-summary")).toHaveTextContent(
      "Missing required: SUPPORT_DB_URL",
    );

    fireEvent.change(screen.getByTestId("agent-env-value-SUPPORT_DB_URL"), {
      target: { value: "postgres://db" },
    });

    expect(screen.getByTestId("agent-env-required-count")).toHaveTextContent(
      "2 of 2 required set",
    );
    expect(screen.queryByTestId("agent-env-missing-summary")).toBeNull();
  });

  it("shows a missing one-of group with the missing required values", () => {
    state.values.data.requiredChoices = [["AGENTCC_API_KEY", "OPENAI_API_KEY"]];
    state.values.data.missingRequiredChoices = [
      ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ];
    show();

    ["AGENTCC_API_KEY", "OPENAI_API_KEY"].forEach((name) => {
      const row = screen.getByTestId(`agent-env-row-${name}`);
      expect(within(row).queryByTestId("required-mark")).toBeNull();
      expect(screen.getByTestId(`agent-env-choice-${name}`)).toHaveTextContent(
        "One of AGENTCC_API_KEY or OPENAI_API_KEY is needed.",
      );
    });
    expect(screen.getByTestId("agent-env-required-count")).toHaveTextContent(
      "1 of 2 required set",
    );
    expect(screen.getByTestId("agent-env-missing-summary")).toHaveTextContent(
      "Missing required: AGENTCC_API_KEY or OPENAI_API_KEY",
    );

    fireEvent.change(screen.getByTestId("agent-env-value-AGENTCC_API_KEY"), {
      target: { value: "cc-key" },
    });

    expect(screen.getByTestId("agent-env-required-count")).toHaveTextContent(
      "2 of 2 required set",
    );
    expect(screen.queryByTestId("agent-env-missing-summary")).toBeNull();
  });

  it("marks a held one-of group without calling it missing", () => {
    state.values.data.names = [
      { name: "OPENAI_API_KEY", required: false, madeByEnvironment: false },
    ];
    state.values.data.requiredChoices = [["AGENTCC_API_KEY", "OPENAI_API_KEY"]];
    state.values.data.missingRequiredChoices = [];
    show();

    expect(
      screen.getByTestId("agent-env-choice-OPENAI_API_KEY"),
    ).toHaveTextContent("One of AGENTCC_API_KEY or OPENAI_API_KEY is needed.");
    expect(screen.queryByTestId("agent-env-row-AGENTCC_API_KEY")).toBeNull();
    expect(screen.getByTestId("agent-env-required-count")).toHaveTextContent(
      "1 of 1 required set",
    );
    expect(screen.queryByTestId("agent-env-missing-summary")).toBeNull();
  });

  it("shows a rejected key under its row, and clears it once the value changes", () => {
    show();
    typeKey("sk-dead");
    fireEvent.click(
      screen.getByRole("button", { name: "Save as a new version" }),
    );
    rejectSave({
      code: "credentials_rejected",
      message: `The provider rejected ${KEY}`,
      details: { invalid: [KEY] },
    });

    const row = screen.getByTestId(`agent-env-row-${KEY}`);
    expect(within(row).getByRole("alert")).toHaveTextContent(
      "The provider rejected this value. Paste a new one.",
    );
    expect(screen.getByTestId(`agent-env-value-${KEY}`)).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(
      within(screen.getByTestId("agent-env-save")).queryByRole("alert"),
    ).toBeNull();

    typeKey("sk-other");
    expect(within(row).queryByRole("alert")).toBeNull();
  });

  it("reads the plain error shape too", () => {
    show();
    typeKey("sk-dead");
    fireEvent.click(
      screen.getByRole("button", { name: "Save as a new version" }),
    );
    rejectSave({ error: "credentials_rejected", invalid: [KEY] });

    expect(
      within(screen.getByTestId(`agent-env-row-${KEY}`)).getByRole("alert"),
    ).toHaveTextContent("The provider rejected this value");
  });

  it("shows any other refusal in the save box", () => {
    show();
    typeKey("sk-new");
    fireEvent.click(
      screen.getByRole("button", { name: "Save as a new version" }),
    );
    rejectSave({ code: "managed_by_environment", message: "Change it there" });

    expect(
      within(screen.getByTestId("agent-env-save")).getByRole("alert"),
    ).toHaveTextContent("Change it there");
    expect(
      within(screen.getByTestId(`agent-env-row-${KEY}`)).queryByRole("alert"),
    ).toBeNull();
  });

  it("discards the draft and its rejection", () => {
    show();
    typeKey("sk-dead");
    fireEvent.click(
      screen.getByRole("button", { name: "Save as a new version" }),
    );
    rejectSave({ code: "credentials_rejected", details: { invalid: [KEY] } });
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));

    expect(screen.queryByTestId("agent-env-save")).toBeNull();
    expect(
      within(screen.getByTestId(`agent-env-row-${KEY}`)).queryByRole("alert"),
    ).toBeNull();
  });

  it("allows uploading .env.dev files without restricting file extensions", async () => {
    show();
    const input = screen.getByLabelText("Upload .env", { selector: "input" });
    expect(input).not.toHaveAttribute("accept");

    const envDev = new File(
      ["ANTHROPIC_API_KEY=sk-ant-dev\nanthropic_key=sk-lower\n"],
      ".env.dev",
      { type: "" },
    );
    envDev.text = async () =>
      "ANTHROPIC_API_KEY=sk-ant-dev\nanthropic_key=sk-lower\n";
    fireEvent.change(input, { target: { files: [envDev] } });

    expect(await screen.findByText("Filled 2 values.")).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-env-row-anthropic_key"),
    ).toBeInTheDocument();
  });

  it("allows editing env values on a non-production version and sends source_version_id", () => {
    state.versions = {
      data: {
        pages: [
          {
            results: [
              {
                id: "v4",
                version_number: 4,
                version_name_display: "v4",
                is_latest: true,
                check: { status: "failed" },
              },
              {
                id: "v2",
                version_number: 2,
                version_name_display: "v2",
                is_production: true,
                check: { status: "passed" },
              },
            ],
          },
        ],
      },
      isLoading: false,
    };

    render(
      <AgentEnvValues agentId="agent-1" agent={agent} versionId="v4" canEdit />,
    );

    expect(state.asked).toEqual(["agent-1", "v4"]);
    expect(
      screen.getByText(
        "Saving changes here makes a new version from v4 with these values.",
      ),
    ).toBeInTheDocument();

    typeKey("sk-v4-fixed");
    fireEvent.click(
      screen.getByRole("button", { name: "Save as a new version" }),
    );

    expect(mutate).toHaveBeenCalledWith(
      {
        kind: "credentials",
        source_version_id: "v4",
        secret_values: { [KEY]: "sk-v4-fixed" },
      },
      expect.any(Object),
    );
  });

  const failedV4 = () => ({
    data: {
      pages: [
        {
          results: [
            {
              id: "v4",
              version_number: 4,
              version_name_display: "v4",
              is_latest: true,
              check: { status: "failed" },
            },
            {
              id: "v2",
              version_number: 2,
              version_name_display: "v2",
              is_production: true,
              check: { status: "passed" },
            },
          ],
        },
      ],
    },
    isLoading: false,
  });

  it("does not carry a value typed on one version into a save from another", () => {
    state.versions = failedV4();
    const at = (versionId) => (
      <AgentEnvValues
        agentId="agent-1"
        agent={agent}
        versionId={versionId}
        canEdit
      />
    );
    const { rerender } = render(at(undefined));

    typeKey("typed-on-v2");
    rerender(at("v4"));

    expect(
      screen.queryByRole("button", { name: "Save as a new version" }),
    ).toBeNull();
    expect(screen.getByTestId(`agent-env-value-${KEY}`)).toHaveValue("");

    rerender(at(undefined));

    expect(screen.getByTestId(`agent-env-value-${KEY}`)).toHaveValue(
      "typed-on-v2",
    );
  });

  it("says production stays put when saving from a non-production version", () => {
    state.versions = failedV4();
    render(
      <AgentEnvValues agentId="agent-1" agent={agent} versionId="v4" canEdit />,
    );

    typeKey("sk-v4-fixed");

    expect(
      screen.getByText(/Production stays on v2: once the check passes/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Once its check passes it becomes the production/),
    ).toBeNull();
  });

  it("names a version past the first page of versions and lists its failed check", () => {
    state.versions = failedV4();
    state.version = {
      id: "v1",
      label: "v1",
      check: "failed",
      checkFailure: { missing: ["SUPPORT_DB_URL"], invalid: [KEY] },
    };
    render(
      <AgentEnvValues agentId="agent-1" agent={agent} versionId="v1" canEdit />,
    );

    expect(state.versionAsked).toEqual(["agent-1", "v1"]);
    expect(
      screen.getByText(
        "Saving changes here makes a new version from v1 with these values.",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("agent-env-row-SUPPORT_DB_URL")).getByRole(
        "alert",
      ),
    ).toHaveTextContent("Missing in v1's check. Add a value.");
    expect(
      within(screen.getByTestId(`agent-env-row-${KEY}`)).getByRole("alert"),
    ).toHaveTextContent("Rejected by the provider in v1's check.");
  });

  it("does not fetch a version the first page of versions already lists", () => {
    state.versions = failedV4();
    render(
      <AgentEnvValues agentId="agent-1" agent={agent} versionId="v4" canEdit />,
    );

    expect(state.versionAsked).toEqual(["agent-1", null]);
  });
});
