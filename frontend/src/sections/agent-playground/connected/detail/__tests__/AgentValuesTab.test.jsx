import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import { useState } from "react";
import { Outlet, Route, Routes, useNavigate } from "react-router-dom";
import AgentValuesTab from "../AgentValuesTab";

const auth = { role: "Owner" };
const route = {
  agentId: "agent-1",
  agent: { id: "agent-1", activeVersionId: "v2", activeVersionNumber: 2 },
};
const state = {};
const mutate = vi.fn();
const snackbar = vi.fn();

vi.mock("../useAgentRoute", () => ({ default: () => route }));
vi.mock("src/api/agents/agentDetail", async () => ({
  ...(await vi.importActual("src/api/agents/agentDetail")),
  useAgentVersionValues: (...args) => {
    state.asked = args;
    return state.values;
  },
  useChangeVersion: () => ({ mutate, isPending: false }),
}));
vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => state.versions,
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: snackbar }),
}));

const loaded = (names, extra = {}) => ({
  isLoading: false,
  data: {
    names,
    missingRequired: [],
    madeByEnvironment: ["AGENT_API_TOKEN", "agent_api_token"],
    ...extra,
  },
});

beforeEach(() => {
  auth.role = "Owner";
  route.agentId = "agent-1";
  route.agent = {
    id: "agent-1",
    activeVersionId: "v2",
    activeVersionNumber: 2,
  };
  mutate.mockReset();
  snackbar.mockReset();
  state.versions = { data: { pages: [{ results: [] }] } };
  state.values = loaded([
    { name: "AGENT_API_TOKEN", required: false, madeByEnvironment: true },
    { name: "DB_URL", required: true, madeByEnvironment: false },
  ]);
});

describe("AgentValuesTab", () => {
  it("lists the production version's names and marks a generated one", () => {
    render(<AgentValuesTab />);

    expect(state.asked).toEqual(["agent-1", "v2"]);
    expect(screen.getByText("DB_URL")).toBeInTheDocument();
    expect(screen.getByText("Required")).toBeInTheDocument();
    expect(
      screen.getByText("Made by the test environment"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/refused while the agent has one of its own/),
    ).toBeInTheDocument();
  });

  it("removes a generated value as one new version", () => {
    render(<AgentValuesTab />);
    const row = screen.getByTestId("agent-value-AGENT_API_TOKEN");
    fireEvent.click(row.querySelector("button"));

    expect(screen.getByText("Removes AGENT_API_TOKEN")).toBeInTheDocument();
    expect(
      screen.getByText(/prepared again before its next run/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save values" }));

    expect(mutate).toHaveBeenCalledWith(
      { kind: "credentials", remove_names: ["AGENT_API_TOKEN"] },
      expect.any(Object),
    );
  });

  it("warns before a required value is removed and after the save", () => {
    render(<AgentValuesTab />);
    const row = screen.getByTestId("agent-value-DB_URL");
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[1]);

    expect(row).toHaveTextContent(
      "builds and runs warn that it is missing until it has one again",
    );
    fireEvent.click(screen.getByRole("button", { name: "Save values" }));
    act(() =>
      mutate.mock.calls[0][1].onSuccess({
        created: true,
        version: { version_name_display: "v3" },
        missing_required_names: ["DB_URL"],
      }),
    );

    expect(snackbar).toHaveBeenCalledWith(
      "Builds and runs warn until DB_URL has a value",
      { variant: "warning" },
    );
  });

  it("changes a value without showing it", () => {
    render(<AgentValuesTab />);
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.change(screen.getByLabelText("New value for DB_URL"), {
      target: { value: "pg://new" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Keep" }));

    expect(screen.getByText("Changes DB_URL")).toBeInTheDocument();
    expect(screen.queryByText(/pg:\/\/new/)).not.toBeInTheDocument();
    expect(screen.queryByText(/prepared again/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save values" }));
    expect(mutate.mock.calls[0][0]).toEqual({
      kind: "credentials",
      secret_values: { DB_URL: "pg://new" },
    });
  });

  it("keeps nothing typed for one agent once another is shown", () => {
    state.values = loaded([
      { name: "DB_URL", required: true, madeByEnvironment: false },
      { name: "API_HOST", required: false, madeByEnvironment: false },
    ]);
    const { rerender } = render(<AgentValuesTab />);
    // A change kept in the draft...
    fireEvent.click(
      within(screen.getByTestId("agent-value-DB_URL")).getByRole("button", {
        name: "Change",
      }),
    );
    fireEvent.change(screen.getByLabelText("New value for DB_URL"), {
      target: { value: "pg://first" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Keep" }));
    expect(screen.getByText("Changes DB_URL")).toBeInTheDocument();
    // ...and a value still being typed.
    fireEvent.click(
      within(screen.getByTestId("agent-value-API_HOST")).getByRole("button", {
        name: "Change",
      }),
    );
    fireEvent.change(screen.getByLabelText("New value for API_HOST"), {
      target: { value: "typed" },
    });

    route.agentId = "agent-2";
    route.agent = {
      id: "agent-2",
      activeVersionId: "v9",
      activeVersionNumber: 9,
    };
    rerender(<AgentValuesTab />);

    expect(screen.queryByText("Changes DB_URL")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save values" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText("New value for API_HOST"),
    ).not.toBeInTheDocument();
    expect(mutate).not.toHaveBeenCalled();
  });

  it("marks an added name as new and a changed one as changed", () => {
    render(<AgentValuesTab />);
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "REDIS_URL" },
    });
    fireEvent.change(screen.getByLabelText("Value"), {
      target: { value: "redis://x" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.change(screen.getByLabelText("New value for DB_URL"), {
      target: { value: "pg://new" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Keep" }));

    expect(
      within(screen.getByTestId("agent-value-REDIS_URL")).getByText("New"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("agent-value-DB_URL")).getByText("Changed"),
    ).toBeInTheDocument();
    expect(screen.getByText("Adds REDIS_URL")).toBeInTheDocument();
  });

  it("refuses a new value under a name the environment makes", () => {
    render(<AgentValuesTab />);
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "agent_api_token" },
    });
    fireEvent.change(screen.getByLabelText("Value"), {
      target: { value: "x" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    expect(
      screen.getByText(/makes this value itself; yours isn't needed/),
    ).toBeInTheDocument();
    expect(screen.queryByText("Save values")).not.toBeInTheDocument();
  });

  it("holds the save while another version is still being checked", () => {
    state.versions = {
      data: {
        pages: [
          {
            results: [
              {
                id: "v3",
                version_number: 3,
                version_name_display: "v3",
                preflight_status: "pending",
              },
            ],
          },
        ],
      },
    };
    render(<AgentValuesTab />);
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);

    expect(screen.getByText(/v3 is still being checked/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save values" })).toBeDisabled();
  });

  it("offers a provider key a change, never a removal", () => {
    state.values = loaded([
      { name: "VAPI_API_KEY", required: false, providerKey: true },
    ]);
    render(<AgentValuesTab />);

    expect(screen.getByRole("button", { name: "Change" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
  });

  it("has nothing to change before there is a production version", () => {
    route.agent = { ...route.agent, activeVersionId: null };
    state.values = { isLoading: false, data: undefined };
    render(<AgentValuesTab />);

    expect(
      screen.getByText(/has no production version yet/),
    ).toBeInTheDocument();
    expect(screen.queryByText("No values yet")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
  });

  it("offers nothing to change after a failed read, only another try", () => {
    const refetch = vi.fn();
    state.values = {
      isLoading: false,
      isError: true,
      error: new Error("boom"),
      data: undefined,
      refetch,
    };
    render(<AgentValuesTab />);

    expect(
      screen.getByText("Couldn't load this agent's values"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No values yet")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });

  it("says no values yet, with the form, when the agent has none", () => {
    state.values = loaded([]);
    render(<AgentValuesTab />);

    expect(screen.getByText("No values yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add" })).toBeInTheDocument();
  });

  it("keeps a removal made while the save went through", () => {
    render(<AgentValuesTab />);
    const remove = (name) =>
      fireEvent.click(
        within(screen.getByTestId(`agent-value-${name}`)).getByRole("button", {
          name: "Remove",
        }),
      );
    remove("AGENT_API_TOKEN");
    fireEvent.click(screen.getByRole("button", { name: "Save values" }));
    remove("DB_URL");

    act(() =>
      mutate.mock.calls[0][1].onSuccess({
        created: true,
        version: { id: "v3", version_name_display: "v3" },
      }),
    );

    expect(screen.getByText("Removes DB_URL")).toBeInTheDocument();
  });

  it("warns how many environments keep their old values", () => {
    render(<AgentValuesTab />);
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    fireEvent.click(screen.getByRole("button", { name: "Save values" }));
    act(() =>
      mutate.mock.calls[0][1].onSuccess({
        created: true,
        version: { id: "v3" },
        followers_to_rebuild: 2,
      }),
    );

    expect(snackbar).toHaveBeenCalledWith(
      "2 environments that follow production keep their old values until they are rebuilt",
      { variant: "warning" },
    );
  });

  it("keeps the draft over a change of tab", () => {
    function Page() {
      const valuesDraft = useState(null);
      const navigate = useNavigate();
      return (
        <>
          <button onClick={() => navigate("/other")}>to other</button>
          <button onClick={() => navigate("/values")}>to values</button>
          <Outlet context={{ valuesDraft }} />
        </>
      );
    }
    render(
      <Routes>
        <Route element={<Page />}>
          <Route path="/values" element={<AgentValuesTab />} />
          <Route path="*" element={<p>other tab</p>} />
        </Route>
      </Routes>,
    );
    fireEvent.click(screen.getByText("to values"));
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[1]);
    fireEvent.click(screen.getByText("to other"));
    expect(screen.getByText("other tab")).toBeInTheDocument();
    fireEvent.click(screen.getByText("to values"));

    expect(screen.getByText("Removes DB_URL")).toBeInTheDocument();
  });

  it("names the required values the agent has none for", () => {
    state.values = loaded([], { missingRequired: ["DB_URL", "KEY"] });
    render(<AgentValuesTab />);

    expect(
      screen.getByText(/needs a value for DB_URL, KEY/),
    ).toBeInTheDocument();
  });

  it("is read-only for a viewer", () => {
    auth.role = "Viewer";
    render(<AgentValuesTab />);
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
  });

  it.each([
    [{ id: "e1", name: "Support env" }, /change its values from Support env\./],
    // An environment this page can't name manages it all the same.
    [null, /change its values from that environment\./],
  ])(
    "is read-only for an agent an environment manages",
    (managedBy, message) => {
      route.agent = { ...route.agent, managedBy, managedByEnvironment: true };
      render(<AgentValuesTab />);
      expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
      expect(screen.getByText(message)).toBeInTheDocument();
    },
  );
});
