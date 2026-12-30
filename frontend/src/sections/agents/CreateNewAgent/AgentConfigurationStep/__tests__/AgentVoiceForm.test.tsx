import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { zodResolver } from "@hookform/resolvers/zod";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { FormProvider, useForm, useFormContext } from "react-hook-form";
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
import type {
  CapabilitiesResponseApi,
  ValidateLiveKitCredentialsResultApi,
} from "src/generated/api-contracts/api.schemas";
import { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import {
  createAgentDefinitionSchema,
  defaultAgentDefinitionValues,
  stepFields,
  type AgentFormValues,
} from "../../../agentDefinitionSchema";
import NextStepButton from "../../NextStepButton";
import AgentVoiceForm from "../AgentVoiceForm";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: 12 }),
}));

const CHECK_URL = `*${endpoints.runTests.validateLiveKitCredentials}`;
const VERIFY_KEY_URL = `*${endpoints.agentDefinitions.verifyApiKey}`;
const VERIFY_ASSISTANT_URL = `*${endpoints.agentDefinitions.verifyAssistantId}`;
const FETCH_ASSISTANT_URL = `*${endpoints.agentDefinitions.fetchAssistantFromProvider}`;

const LIVEKIT = {
  provider: "livekit_bridge",
  livekitUrl: "wss://project.example.test",
  livekitApiKey: "first-key",
  livekitApiSecret: "first-secret",
  livekitAgentName: "support-agent",
} satisfies Partial<AgentFormValues>;

const NO_SOURCE = { available: false, reason: "Off" };
const CAPABILITIES: CapabilitiesResponseApi = {
  deployment_flavor: "cloud_image",
  display_mode: "cloud",
  license_state: "not_applicable",
  features: {},
  voice_provider_import_enabled: true,
  experiment_run_sources: {
    workspace_id: "11111111-1111-4111-8111-111111111111",
    sources: {
      prompt: NO_SOURCE,
      agent: NO_SOURCE,
      http: NO_SOURCE,
      a2a: NO_SOURCE,
      mcp_tool: NO_SOURCE,
      traces: NO_SOURCE,
      voice: NO_SOURCE,
    },
  },
};

const server = setupServer();

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
});
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

function NextStep() {
  const { control, trigger } = useFormContext();
  return (
    <NextStepButton
      control={control}
      step={1}
      onNext={() => trigger(stepFields[1])}
    />
  );
}

/** The wizard's second step: its form, its own Next button and a full check. */
function VoiceStep({
  values,
  onValid,
}: {
  values: Partial<AgentFormValues>;
  onValid?: () => void;
}) {
  const methods = useForm<AgentFormValues>({
    resolver: zodResolver(createAgentDefinitionSchema()),
    defaultValues: {
      ...defaultAgentDefinitionValues,
      agentType: "voice",
      agentName: "Support agent",
      ...values,
    },
  });
  return (
    <FormProvider {...methods}>
      <AgentVoiceForm />
      <NextStep />
      <button onClick={methods.handleSubmit(onValid ?? (() => {}))}>
        Submit
      </button>
    </FormProvider>
  );
}

function openStep(
  values: Partial<AgentFormValues> = {},
  onValid?: () => void,
) {
  server.use(
    http.get("*/api/capabilities/", () => HttpResponse.json(CAPABILITIES)),
  );
  render(<VoiceStep values={values} onValid={onValid} />);
}

const field = (label: RegExp | string) =>
  screen.getByLabelText<HTMLInputElement>(label);
const labels = () =>
  [...document.querySelectorAll("label")]
    .map((label) => label.textContent?.replace(/[\s*]+$/, ""))
    .filter(Boolean);
const button = (name: string) => screen.getByRole("button", { name });
const messageUnder = (label: RegExp) =>
  field(label).closest(".MuiFormControl-root")?.textContent;

async function pick(label: RegExp, option: string | RegExp) {
  await userEvent.click(field(label));
  await userEvent.click(await screen.findByRole("menuitem", { name: option }));
}

const PROVIDER = /^Voice\/Chat Provider/;
const LIVEKIT_KEY = /^LiveKit API Key/;

const checkResult = (result: ValidateLiveKitCredentialsResultApi) =>
  HttpResponse.json({ status: true, result });

/** Answers the check, saying yes only to `acceptedKey`. */
function serveCheck(acceptedKey: string) {
  const bodies: Record<string, unknown>[] = [];
  server.use(
    http.post(CHECK_URL, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      bodies.push(body);
      return checkResult(
        body.api_key === acceptedKey
          ? { valid: true }
          : { valid: false, error: "LiveKit refused this key" },
      );
    }),
  );
  return bodies;
}

describe("the fields each provider asks for", () => {
  const always = ["Voice/Chat Provider"];
  const hosted = ["Authentication Method", "Provider API Key", "Assistant ID"];
  const livekit = [
    "LiveKit Server URL",
    "LiveKit API Key",
    "LiveKit API Secret",
    "Agent Name",
    "Room Config JSON (Optional)",
  ];
  const sessions = ["Max Concurrent Sessions"];

  it.each([
    ["Vapi", [...always, ...hosted, ...sessions]],
    ["Retell", [...always, ...hosted, ...sessions]],
    ["Bland.ai", [...always, ...hosted]],
    ["LiveKit", [...always, ...livekit, ...sessions]],
    ["Others", always],
  ])("%s", async (provider, expected) => {
    openStep();

    await pick(PROVIDER, provider);

    expect(labels()).toEqual(expected);
  });

  it.each([
    ["a username and password", "basicAuth", ["Username", "Password"]],
    ["a token", "bearerToken", ["Token"]],
    ["nothing", "noAuth", []],
  ])(
    "asks another provider for %s",
    (_what, authenticationMethod, expected) => {
      openStep({ provider: "others", authenticationMethod });

      expect(labels()).toEqual(["Voice/Chat Provider", ...expected]);
    },
  );

  it("asks for a phone number only when the call is placed by phone", async () => {
    openStep({ provider: "vapi" });
    expect(screen.queryByLabelText(/Contact Number/)).toBeNull();

    await userEvent.click(button("Phone"));
    expect(field(/Country Code/)).toBeInTheDocument();
    expect(field(/Contact Number/)).toBeInTheDocument();

    await userEvent.click(button("Web"));
    expect(screen.queryByLabelText(/Contact Number/)).toBeNull();
  });

  it("forgets the key and assistant of the provider that was left", async () => {
    openStep({ provider: "vapi", apiKey: "vapi-key", assistantId: "asst_1" });

    await pick(PROVIDER, "Retell");

    expect(field(/^Provider API Key/)).toHaveValue("");
    expect(field(/^Assistant ID/)).toHaveValue("");
    expect(field(/^Authentication Method/)).toHaveValue("API Key");
  });

  it("forgets the LiveKit credentials when LiveKit is left", async () => {
    serveCheck("first-key");
    openStep(LIVEKIT);

    await pick(PROVIDER, "Vapi");
    await pick(PROVIDER, "LiveKit");

    expect(field(/^LiveKit Server URL/)).toHaveValue("");
    expect(field(LIVEKIT_KEY)).toHaveValue("");
    expect(field(/^LiveKit API Secret/)).toHaveValue("");
    expect(field(/^Agent Name/)).toHaveValue("");
  });

  it("takes calls only inbound at another provider's endpoint", async () => {
    openStep({ provider: "vapi", inbound: false });
    expect(button("Outbound")).toHaveAttribute("aria-pressed", "true");

    await pick(PROVIDER, "Others");

    expect(button("Inbound")).toHaveAttribute("aria-pressed", "true");
    expect(button("Outbound")).toBeDisabled();
    expect(
      screen.getByText(/Outbound is not supported for the Others provider/),
    ).toBeInTheDocument();
  });
});

describe("required fields", () => {
  it("needs no key for an inbound agent at a provider", async () => {
    openStep({ provider: "vapi" });

    await userEvent.click(button("Next"));

    expect(screen.queryByText(/is required/)).toBeNull();
  });

  it("needs a key and an assistant for an outbound agent", async () => {
    openStep({ provider: "vapi", authenticationMethod: "api_key" });
    await userEvent.click(button("Outbound"));

    await userEvent.click(button("Next"));

    await waitFor(() =>
      expect(messageUnder(/^Provider API Key/)).toContain(
        "API key is required",
      ),
    );
    expect(messageUnder(/^Assistant ID/)).toContain("Assistant ID is required");
  });

  it("says which of the key and the assistant the provider refuses", async () => {
    server.use(
      http.post(VERIFY_KEY_URL, () =>
        HttpResponse.json({ status: true, result: "Verified" }),
      ),
      http.post(VERIFY_ASSISTANT_URL, () =>
        HttpResponse.json(
          { status: false, result: "No such assistant" },
          { status: 400 },
        ),
      ),
    );
    openStep({
      provider: "vapi",
      authenticationMethod: "api_key",
      apiKey: "vapi-key",
      assistantId: "asst_unknown",
      inbound: false,
    });

    await userEvent.click(button("Next"));

    await waitFor(() =>
      expect(messageUnder(/^Assistant ID/)).toContain("Invalid assistant ID"),
    );
    expect(messageUnder(/^Provider API Key/)).not.toContain("Invalid API key");
  });

  it("needs a full number for a call placed by phone", async () => {
    openStep({ provider: "vapi" });
    await userEvent.click(button("Phone"));

    await userEvent.click(button("Next"));

    await waitFor(() =>
      expect(messageUnder(/Contact Number/)).toContain(
        "Contact number is required for a phone simulation",
      ),
    );
    expect(messageUnder(/Country Code/)).toContain(
      "Country code is required for a phone simulation",
    );

    await userEvent.type(field(/Contact Number/), "12345");
    await userEvent.click(button("Next"));
    await waitFor(() =>
      expect(messageUnder(/Contact Number/)).toContain(
        "Contact number must contain at least 7 digits including the country code",
      ),
    );
  });

  it("accepts a 9-digit Australian mobile number with its country code", async () => {
    const onValid = vi.fn();
    openStep(
      {
        provider: "vapi",
        description: "Support call",
        commitMessage: "Validate phone",
      },
      onValid,
    );
    await userEvent.click(button("Phone"));
    await pick(/Country Code/, /Australia.*\+61/);
    await userEvent.type(field(/Contact Number/), "412345678");

    await userEvent.click(button("Submit"));

    await waitFor(() => expect(onValid).toHaveBeenCalledTimes(1));
    expect(messageUnder(/Contact Number/)).not.toContain(
      "Contact number must",
    );
  });

  it("names every LiveKit field left empty", async () => {
    openStep({ provider: "livekit_bridge" });
    expect(button("Next")).toBeDisabled();

    await userEvent.click(button("Submit"));

    await waitFor(() =>
      expect(messageUnder(/^LiveKit Server URL/)).toContain(
        "LiveKit Server URL is required",
      ),
    );
    expect(messageUnder(LIVEKIT_KEY)).toContain("LiveKit API Key is required");
    expect(messageUnder(/^LiveKit API Secret/)).toContain(
      "LiveKit API Secret is required",
    );
    expect(messageUnder(/^Agent Name/)).toContain("Agent Name is required");
  });

  it("waits for the login of another provider's endpoint", async () => {
    openStep({ provider: "others", authenticationMethod: "basicAuth" });
    expect(button("Next")).toBeDisabled();

    await userEvent.type(field(/^Username/), "someone");
    expect(button("Next")).toBeDisabled();

    await userEvent.type(field(/^Password/), "something");
    expect(button("Next")).toBeEnabled();
  });
});

describe("the LiveKit connection check", () => {
  it("checks what was typed and opens the next step", async () => {
    const bodies = serveCheck("first-key");
    openStep(LIVEKIT);
    expect(button("Next")).toBeDisabled();

    await userEvent.click(button("Test Connection"));

    expect(
      await screen.findByText("Connection successful"),
    ).toBeInTheDocument();
    expect(button("Next")).toBeEnabled();
    expect(bodies).toEqual([
      {
        livekit_url: "wss://project.example.test",
        api_key: "first-key",
        api_secret: "first-secret",
        agent_name: "support-agent",
      },
    ]);
  });

  it("checks by itself once typing has paused", async () => {
    const bodies = serveCheck("first-key");
    openStep(LIVEKIT);

    expect(
      await screen.findByText("Connection successful", undefined, {
        timeout: 5000,
      }),
    ).toBeInTheDocument();
    expect(bodies).toHaveLength(1);
  });

  it("shows why LiveKit refused and keeps the next step closed", async () => {
    serveCheck("another-key");
    openStep(LIVEKIT);

    await userEvent.click(button("Test Connection"));

    expect(
      await screen.findByText("LiveKit refused this key"),
    ).toBeInTheDocument();
    expect(button("Next")).toBeDisabled();
  });

  it.each([
    ["the server URL", /^LiveKit Server URL/],
    ["the API key", LIVEKIT_KEY],
    ["the API secret", /^LiveKit API Secret/],
    ["the agent name", /^Agent Name/],
  ])("is no longer connected once %s changes", async (_what, label) => {
    serveCheck("first-key");
    openStep(LIVEKIT);
    await userEvent.click(button("Test Connection"));
    await screen.findByText("Connection successful");

    await userEvent.type(field(label), "x");

    expect(screen.queryByText("Connection successful")).toBeNull();
    await waitFor(() => expect(button("Next")).toBeDisabled());
  });

  it("remembers a passed check while another provider is picked", async () => {
    const bodies = serveCheck("first-key");
    openStep(LIVEKIT);
    await userEvent.click(button("Test Connection"));
    await screen.findByText("Connection successful");

    await pick(PROVIDER, "Vapi");
    await pick(PROVIDER, "LiveKit");
    expect(button("Next")).toBeDisabled();
    await userEvent.type(field(/^LiveKit Server URL/), LIVEKIT.livekitUrl);
    await userEvent.type(field(LIVEKIT_KEY), LIVEKIT.livekitApiKey);
    await userEvent.type(
      field(/^LiveKit API Secret/),
      LIVEKIT.livekitApiSecret,
    );
    await userEvent.type(field(/^Agent Name/), LIVEKIT.livekitAgentName);

    expect(screen.getByText("Connection successful")).toBeInTheDocument();
    expect(button("Next")).toBeEnabled();
    // Longer than the pause before the step checks by itself.
    await new Promise((resolve) => setTimeout(resolve, 1700));
    expect(bodies).toHaveLength(1);
  });

  it("ignores the answer for a key that was replaced while it was checked", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let answered = false;
    server.use(
      http.post(CHECK_URL, async ({ request }) => {
        const body = (await request.json()) as { api_key?: string };
        if (body.api_key !== "first-key") {
          return checkResult({ valid: false, error: "Wrong key" });
        }
        await held;
        answered = true;
        return checkResult({ valid: true });
      }),
    );
    openStep(LIVEKIT);
    await userEvent.click(button("Test Connection"));
    await screen.findByText("Testing connection...");

    await userEvent.type(field(LIVEKIT_KEY), "-replaced");
    release();

    await waitFor(() => expect(answered).toBe(true));
    expect(
      await screen.findByText("Wrong key", undefined, { timeout: 5000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Connection successful")).toBeNull();
    expect(button("Next")).toBeDisabled();
  });
});

describe("reading the assistant from its provider", () => {
  it("fills the form once the key and the assistant are typed", async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(FETCH_ASSISTANT_URL, async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json({
          status: true,
          result: {
            name: "Booking line",
            assistant_id: "asst_synced",
            prompt: "Take bookings.",
            commit_message: "Synced",
          },
        });
      }),
    );
    openStep({ provider: "vapi", apiKey: "vapi-key" });

    await userEvent.type(field(/^Assistant ID/), "asst_1");

    await waitFor(() =>
      expect(field(/^Assistant ID/)).toHaveValue("asst_synced"),
    );
    expect(screen.getByText("Synced with vapi")).toBeInTheDocument();
    expect(bodies).toEqual([
      { api_key: "vapi-key", assistant_id: "asst_1", provider: "vapi" },
    ]);
  });
});
