import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import RefusedValuesForm from "../forms/RefusedValuesForm";
import { valuesFromPreflight } from "../forms/refusedValues";

const change = vi.hoisted(() => vi.fn());

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({
      mutate: (_vars, { onSuccess }) =>
        onSuccess({
          secret_ref: "ref-1",
          environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
          name: "sa.json",
          size: 2,
        }),
      isPending: false,
      isError: false,
    }),
  }),
);

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: () => ({ data: undefined, refetch: vi.fn() }),
  useChangeVersion: () => ({ mutate: change, isPending: false }),
}));

const REJECTED = "OPENAI_API_KEY";
const MISSING = "SEARCH_TOKEN";
const FILE = "GOOGLE_APPLICATION_CREDENTIALS_JSON";

const rows = valuesFromPreflight({
  ready_to_submit: false,
  rejected: [REJECTED],
  credential_files: [FILE],
  checks: [
    { id: "credentials_present", status: "failed", missing: [MISSING] },
    { id: "credential_files", status: "failed", missing: [FILE] },
  ],
});

const build = (overrides) => ({
  status: "done",
  committing: false,
  valuesToFix: [],
  agentValuesToFix: [],
  keysAgentId: null,
  updateValues: vi.fn(),
  agentKeysSaved: vi.fn(),
  ...overrides,
});

const upload = () =>
  fireEvent.change(screen.getByLabelText(`Credential file for ${FILE}`), {
    target: { files: [new File(["{}"], "sa.json")] },
  });

beforeEach(() => change.mockReset());

describe("RefusedValuesForm", () => {
  it("asks for rejected, missing and file values in the drawer's own form", () => {
    const fixes = build({ valuesToFix: rows });
    render(<RefusedValuesForm build={fixes} canEdit />);

    const list = within(screen.getByTestId("values-to-update-rows"));
    expect(list.getByText("Rejected by the provider")).toBeVisible();
    expect(list.getAllByText("Missing")).toHaveLength(2);
    expect(screen.queryByLabelText(FILE)).toBeNull();
    const submit = screen.getByRole("button", { name: "Update and continue" });
    expect(
      list.queryByRole("button", { name: "Update and continue" }),
    ).toBeNull();

    fireEvent.change(screen.getByLabelText(REJECTED), {
      target: { value: "sk-new" },
    });
    fireEvent.change(screen.getByLabelText(MISSING), {
      target: { value: "tok" },
    });
    expect(submit).toBeDisabled();
    upload();
    fireEvent.click(submit);

    expect(fixes.updateValues).toHaveBeenCalledWith({
      values: { [MISSING]: "tok", [REJECTED]: "sk-new" },
      files: [expect.objectContaining({ secret_ref: "ref-1" })],
    });
  });

  it("asks for every one of the agent's values, missing ones included", () => {
    render(
      <RefusedValuesForm
        build={build({ agentValuesToFix: rows, keysAgentId: "a1" })}
        canEdit
      />,
    );

    const list = within(screen.getByTestId("agent-keys-rows"));
    expect(list.getByText("Rejected by the provider")).toBeVisible();
    expect(list.getAllByText("Missing")).toHaveLength(2);
    expect(
      screen.getByLabelText(`Credential file for ${FILE}`),
    ).toHaveAttribute("type", "file");
    const save = screen.getByRole("button", {
      name: "Save to the agent and continue",
    });

    fireEvent.change(screen.getByLabelText(REJECTED), {
      target: { value: "sk-new" },
    });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText(MISSING), {
      target: { value: "tok" },
    });
    upload();
    fireEvent.click(save);

    expect(change.mock.calls[0][0]).toEqual({
      kind: "credentials",
      secret_values: { [REJECTED]: "sk-new", [MISSING]: "tok" },
      files: ["ref-1"],
    });
  });

  it("leaves the drawer's values to the fields above when they are inline", () => {
    render(
      <RefusedValuesForm
        build={build({ valuesToFix: rows })}
        canEdit
        valuesInline
      />,
    );

    expect(screen.queryByTestId("values-to-update")).toBeNull();
    expect(screen.queryByTestId("values-to-update-rows")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Update and continue" }),
    ).toBeNull();
  });

  it("still asks for the agent's values when the drawer's are inline", () => {
    render(
      <RefusedValuesForm
        build={build({
          valuesToFix: rows,
          agentValuesToFix: rows,
          keysAgentId: "a1",
        })}
        canEdit
        valuesInline
      />,
    );

    expect(screen.getByTestId("agent-keys-rows")).toBeInTheDocument();
    expect(screen.queryByTestId("values-to-update-rows")).toBeNull();
  });

  it("reads missing keys from credentials_present when status is warn and ready_to_submit is true", () => {
    const warnRows = valuesFromPreflight({
      ready_to_submit: true,
      rejected: [],
      credential_files: [FILE],
      checks: [
        { id: "credentials_present", status: "warn", missing: [MISSING] },
        { id: "credential_files", status: "warn", missing: [FILE] },
      ],
    });

    expect(warnRows).toEqual([
      { name: FILE, reason: "missing", kind: "file" },
      { name: MISSING, reason: "missing", kind: "value" },
    ]);
  });
});
