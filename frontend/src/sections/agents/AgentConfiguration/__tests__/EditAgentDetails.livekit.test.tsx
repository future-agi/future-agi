import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { useForm } from "react-hook-form";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import {
  defaultAgentDefinitionValues,
  type AgentFormValues,
} from "../../agentDefinitionSchema";
import EditAgentDetails from "../EditAgentDetails";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: 12 }),
}));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));

const server = setupServer();
let bodies: Record<string, unknown>[] = [];

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
});
beforeEach(() => {
  bodies = [];
  server.use(
    http.get("*/api/capabilities/", () =>
      HttpResponse.json({ voice_provider_import_enabled: true, features: {} }),
    ),
    http.post(
      `*${endpoints.runTests.validateLiveKitCredentials}`,
      async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        bodies.push(body);
        return HttpResponse.json(
          body.api_key === "good-key"
            ? { valid: true }
            : { valid: false, error: "LiveKit refused this key" },
        );
      },
    ),
  );
});
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

function EditForm({ apiKey = "good-key" }: { apiKey?: string }) {
  const form = useForm<AgentFormValues>({
    defaultValues: {
      ...defaultAgentDefinitionValues,
      agentType: "voice",
      agentName: "Support agent",
      provider: "livekit_bridge",
      livekitUrl: "wss://project.example.test",
      livekitApiKey: apiKey,
      livekitApiSecret: "secret",
      livekitAgentName: "support",
    },
  });
  return (
    <EditAgentDetails
      control={form.control}
      errors={form.formState.errors}
      trigger={form.trigger}
      setValue={form.setValue}
      getValues={form.getValues}
      clearErrors={form.clearErrors}
      agentKind="hosted"
    />
  );
}

const button = (name: string) => screen.getByRole("button", { name });
const testConnection = () => userEvent.click(button("Test Connection"));

async function pickProvider(name: string) {
  await userEvent.click(screen.getByLabelText(/^Provider\b(?! API)/));
  await userEvent.click(await screen.findByRole("menuitem", { name }));
}

describe("checking a saved agent's LiveKit credentials", () => {
  it.each([
    ["the server URL", /^LiveKit Server URL/],
    ["the API key", /^LiveKit API Key/],
    ["the API secret", /^LiveKit API Secret/],
  ])("is no longer connected once %s changes", async (_what, label) => {
    render(<EditForm />);
    await testConnection();
    await screen.findByRole("button", { name: "Connected" });

    await userEvent.type(screen.getByLabelText(label), "x");

    await waitFor(() => expect(button("Test Connection")).toBeEnabled());
    expect(bodies).toHaveLength(1);
  });

  it("remembers the answer while another provider is picked", async () => {
    render(<EditForm />);
    await testConnection();
    await screen.findByRole("button", { name: "Connected" });

    await pickProvider("Vapi");
    await pickProvider("LiveKit");
    for (const [label, value] of [
      [/^LiveKit Server URL/, "wss://project.example.test"],
      [/^LiveKit API Key/, "good-key"],
      [/^LiveKit API Secret/, "secret"],
      [/^Agent Name/, "support"],
    ] as const) {
      const fields = screen.getAllByLabelText(label);
      await userEvent.type(fields[fields.length - 1], value);
    }

    expect(button("Connected")).toBeEnabled();
    expect(bodies).toHaveLength(1);
  });

  it("says why LiveKit refused", async () => {
    render(<EditForm apiKey="bad-key" />);

    await testConnection();

    expect(
      await screen.findByText("LiveKit refused this key"),
    ).toBeInTheDocument();
    expect(button("Failed")).toBeEnabled();
  });
});
