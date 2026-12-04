import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

const nav = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => nav.navigate,
}));
const envs = vi.hoisted(() => ({ rows: [], answer: null }));
vi.mock("src/api/simulate-environments/environments", () => ({
  useMyEnvironments: () => envs.answer ?? { data: { rows: envs.rows } },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const { default: CreateEnvironmentTestDialog } = await import(
  "../CreateEnvironmentTestDialog"
);

const ENV = "11111111-1111-1111-1111-111111111111";
const IMPORT = "22222222-2222-2222-2222-222222222222";

const renderDialog = (props = {}) => {
  const onClose = vi.fn();
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { mutations: { retry: false } } })
      }
    >
      <CreateEnvironmentTestDialog
        open
        onClose={onClose}
        projectId="p1"
        sourceKind="session"
        ids={["s1", "s2"]}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { onClose };
};

const pickEnvironment = () =>
  fireEvent.change(screen.getByTestId("evidence-environment"), {
    target: { value: ENV },
  });

beforeEach(() => {
  axios.post.mockReset();
  nav.navigate.mockReset();
  envs.rows = [{ id: ENV, name: "Refunds" }];
  envs.answer = null;
});

const renderRows = (props = {}) =>
  renderDialog({
    projectId: undefined,
    datasetId: "d1",
    sourceKind: "dataset",
    ids: ["r1", "r2"],
    ...props,
  });

describe("CreateEnvironmentTestDialog", () => {
  it("imports into the picked environment and opens its review", async () => {
    axios.post.mockResolvedValue({ data: { id: IMPORT, cases: [] } });
    const { onClose } = renderDialog();
    expect(
      screen.getByText(/2 sessions from this project/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Create environment test" }),
    ).toBeDisabled();

    pickEnvironment();
    await userEvent.click(
      screen.getByRole("button", { name: "Create environment test" }),
    );

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(axios.post).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV}/evidence-imports/`,
      { project_id: "p1", source_kind: "session", ids: ["s1", "s2"] },
    );
    const [to] = nav.navigate.mock.calls.at(-1);
    expect(to).toContain(ENV);
    expect(to).toContain("scenarios");
    expect(to).toMatch(new RegExp(`[?&]import=${IMPORT}$`));
  });

  it("keeps the dialog and says why when the import is refused", async () => {
    axios.post.mockRejectedValue({
      statusCode: 400,
      message: "These sessions are not in this project.",
    });
    const { onClose } = renderDialog();
    pickEnvironment();
    await userEvent.click(
      screen.getByRole("button", { name: "Create environment test" }),
    );

    expect(
      await screen.findByText("These sessions are not in this project."),
    ).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(nav.navigate).not.toHaveBeenCalled();
  });

  it("says there is nothing to import into without an environment", () => {
    envs.rows = [];
    renderDialog();
    expect(
      screen.getByText("No environment to import into yet. Create one first."),
    ).toBeInTheDocument();
  });

  it("says it is loading, not that there is none, before the list answers", () => {
    envs.answer = { data: undefined, isError: false };
    renderDialog();
    expect(
      screen.getByRole("progressbar", { name: "Loading your environments…" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No environment to import into/)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Create environment test" }),
    ).toBeDisabled();
  });

  it("says the list failed, not that there is none", () => {
    const refetch = vi.fn();
    envs.answer = { data: undefined, isError: true, refetch };
    renderDialog();
    expect(
      screen.getByText(/Couldn't load your environments/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No environment to import into/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalled();
  });
});

// The Datasets-page shortcut asks for the environment only, then lands in
// that environment's Add scenarios drawer with the dataset and rows picked.
describe("CreateEnvironmentTestDialog: dataset rows", () => {
  it("asks only for the environment, then hands the rows to its drawer", async () => {
    const { onClose } = renderRows();
    expect(
      screen.getByText(
        "Pick the environment these rows test. You set what each column becomes there.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Conversation column/)).toBeNull();
    expect(
      screen.queryByRole("checkbox", {
        name: "These rows come from production",
      }),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();

    pickEnvironment();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(onClose).toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
    expect(nav.navigate).toHaveBeenCalledWith(
      `/dashboard/simulate/environments/${ENV}?tab=scenarios&add=dataset&dataset=d1`,
      {
        state: {
          source: "dataset",
          row_ids: ["r1", "r2"],
          selected_all_rows: false,
        },
      },
    );
  });

  it("hands over Select all with the rows left out", async () => {
    renderRows({ ids: ["r9"], selectedAllRows: true });
    pickEnvironment();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(nav.navigate.mock.calls.at(-1)[1]).toEqual({
      state: { source: "dataset", row_ids: ["r9"], selected_all_rows: true },
    });
  });
});
