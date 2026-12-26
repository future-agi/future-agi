import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { endpoints } from "src/utils/axios";
import { ROLES } from "src/utils/rolePermissionMapping";
import { render } from "src/utils/test-utils";
import CreateNewAgentDefinitionView from "../CreateNewAgentDefinitionView";
import SimulationAgentEmptyScreen from "../SimulationAgentEmptyScreen";

vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

const signedIn = vi.hoisted(() => ({ role: "", workspaceRole: "" }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: signedIn.role }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: signedIn.workspaceRole }),
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);

const CREATE_URL = `*${endpoints.agentDefinitions.create}`;
const KNOWLEDGE_URL = `*${endpoints.knowledge.pickerList}`;
const AGENT_ID = "11111111-1111-4111-8111-111111111111";

const server = setupServer();

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
  // The answers hold only what these pages read, not the whole contract.
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => server.resetHandlers());
afterAll(() => {
  server.close();
  vi.restoreAllMocks();
});

const signInAs = (role: string, workspaceRole = "") =>
  Object.assign(signedIn, { role, workspaceRole });

const button = (name: string) => screen.getByRole("button", { name });

const VIEWERS: [string, string, string][] = [
  ["a Viewer", ROLES.VIEWER, ""],
  [
    "a Member who is a Viewer in this workspace",
    ROLES.MEMBER,
    ROLES.WORKSPACE_VIEWER,
  ],
];

/** Fills the wizard for a chat agent, up to its last button. */
async function fillWizard() {
  const created: unknown[] = [];
  server.use(
    http.get("*/api/capabilities/", () => HttpResponse.json({ features: {} })),
    http.get(KNOWLEDGE_URL, () =>
      HttpResponse.json({ status: true, result: { table_data: [] } }),
    ),
    http.post(CREATE_URL, async ({ request }) => {
      created.push(await request.json());
      return HttpResponse.json(
        { message: "Created", agent: { id: AGENT_ID } },
        { status: 201 },
      );
    }),
  );
  render(<CreateNewAgentDefinitionView />);
  await userEvent.click(screen.getByLabelText(/Agent type/i));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Chat" }));
  await userEvent.type(screen.getByLabelText(/Agent name/), "Support");
  await userEvent.click(button("Next"));
  await screen.findByText("Agent Configuration", { selector: "p" });
  await userEvent.click(button("Next"));
  await userEvent.type(await screen.findByLabelText(/Prompt/), "Answer well.");
  await userEvent.type(screen.getByLabelText(/Commit/i), "First");
  return created;
}

describe("creating an agent definition", () => {
  it.each(VIEWERS)("is closed to %s", async (_who, role, workspaceRole) => {
    signInAs(role, workspaceRole);
    const created = await fillWizard();

    expect(button("Create agent definition")).toBeDisabled();
    await userEvent.type(screen.getByLabelText(/Commit/i), "{Enter}");

    expect(created).toEqual([]);
  });

  it("is open to a Member", async () => {
    signInAs(ROLES.MEMBER);
    const created = await fillWizard();

    await userEvent.click(button("Create agent definition"));

    await waitFor(() => expect(created).toHaveLength(1));
  });
});

describe("the empty agents page", () => {
  it.each(VIEWERS)(
    "gives %s no way to start creating",
    (_who, role, workspaceRole) => {
      signInAs(role, workspaceRole);
      render(<SimulationAgentEmptyScreen />);

      expect(button("Start Agent Testing")).toBeDisabled();
    },
  );

  it("lets a Member start creating", () => {
    signInAs(ROLES.MEMBER);
    render(<SimulationAgentEmptyScreen />);

    expect(button("Start Agent Testing")).toBeEnabled();
  });
});
