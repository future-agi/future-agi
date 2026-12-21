import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  render as baseRender,
  screen,
  fireEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

const navigate = vi.fn();
let keySeq = 0;
vi.mock("notistack", async () => ({
  ...(await vi.importActual("notistack")),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

// A hosted platform's API key is sent write-only with preflight and create.
vi.mock("src/api/harness/harness", () => ({
  preflightHarnessJob: vi.fn(),
  createHarnessJob: vi.fn(),
  harnessIdempotencyKey: vi.fn(() => `idem-${(keySeq += 1)}`),
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
}));

const { preflightHarnessJob, createHarnessJob } = await import(
  "src/api/harness/harness"
);
const { enqueueSnackbar } = await import("notistack");
const { default: PanelHostedPlatform } = await import(
  "../panels/PanelHostedPlatform"
);
const { useEnvironmentsStore, resetEnvironmentsStore } = await import(
  "../store/useEnvironmentsStore"
);

const PASS = {
  ready_to_submit: true,
  credentials: {
    scanned_files: 0,
    detected_connectors: ["vapi"],
    requirements: [
      {
        environment_name: "VAPI_API_KEY",
        purpose: "target_provider",
        required: true,
        status: "configured",
      },
    ],
    credential_choices: [],
    probe: [
      {
        provider: "vapi_target",
        label: "Vapi agent",
        aliases: ["VAPI_API_KEY"],
        ok: true,
        message: "Agent found",
      },
    ],
  },
};

const render = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

const fillCreds = () => {
  fireEvent.change(screen.getByPlaceholderText("asst_9f2c…"), {
    target: { value: "asst_x" },
  });
  fireEvent.change(screen.getByPlaceholderText("sk-…"), {
    target: { value: "sk-x" },
  });
};

const runPreflight = () =>
  fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
const connectOnly = () =>
  fireEvent.click(screen.getByRole("radio", { name: "Connect only" }));
const buildBtn = () =>
  screen.getByRole("button", { name: /Build environment/ });
const preflightRow = () => screen.getByTestId("preflight-row");
const rowOf = (name) =>
  within(preflightRow()).getByText(name).parentElement.parentElement;

const type = (placeholder, value) =>
  fireEvent.change(screen.getByPlaceholderText(placeholder), {
    target: { value },
  });

const fillLiveKitPhone = () => {
  fireEvent.click(screen.getByText("LiveKit"));
  fireEvent.click(screen.getByText("Phone"));
  type("You are a friendly returns agent for Acme…", "You handle returns.");
  type("Number to call for the simulation", "4155551234");
  type("returns-line-agent", "returns-agent");
  type("wss://your-project.livekit.cloud", "wss://demo.livekit.cloud");
  type("APIxxxxxxxxxxxx", "lk-key");
  type("secret…", "lk-secret");
};

beforeEach(() => {
  resetEnvironmentsStore();
  navigate.mockReset();
  preflightHarnessJob.mockReset();
  createHarnessJob.mockReset();
  enqueueSnackbar.mockReset();
});

const createdBody = () => createHarnessJob.mock.calls[0][0];

describe("PanelHostedPlatform", () => {
  it("renders six agent-type chips with Browser and Computer use live and two coming soon", () => {
    render(<PanelHostedPlatform />);
    expect(screen.getByText("Voice")).toBeInTheDocument();
    expect(screen.getByText("Chat")).toBeInTheDocument();
    expect(screen.getByText("Browser")).toBeInTheDocument();
    expect(screen.getByText("Computer use")).toBeInTheDocument();
    expect(screen.getByText("Robotics")).toBeInTheDocument();
    // 2 coming-soon agent types (Code / Robotics) + the 2 coming-soon voice
    // platforms (Bland, ElevenLabs — neither a live hosted connector yet, so a
    // submit would 400).
    expect(screen.getAllByLabelText("Coming soon")).toHaveLength(4);
  });

  it("keeps Voice selected when a coming-soon type is clicked", () => {
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("Code"));
    expect(screen.getByLabelText("Vapi")).toBeInTheDocument();
  });

  it("shows the voice roster with wordmarks and named marks", () => {
    render(<PanelHostedPlatform />);
    expect(screen.queryByText("Vapi")).toBeNull();
    expect(screen.queryByText("Retell AI")).toBeNull();
    expect(screen.getByLabelText("Vapi")).toBeInTheDocument();
    expect(screen.getByLabelText("Retell AI")).toBeInTheDocument();
    expect(screen.getByText("Bland.ai")).toBeInTheDocument();
    expect(screen.getByText("ElevenLabs")).toBeInTheDocument();
    expect(screen.getByText("LiveKit")).toBeInTheDocument();
  });

  it("switches to the chat roster and clears the id/key fields", () => {
    render(<PanelHostedPlatform />);
    fireEvent.change(screen.getByPlaceholderText("asst_9f2c…"), {
      target: { value: "asst_x" },
    });
    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-x" },
    });
    fireEvent.click(screen.getByText("Chat"));

    // Chat defaults to the chat endpoint, listed first; OpenAI Assistants is a
    // coming-soon chip. Switching agent type clears the id/key.
    expect(screen.getByText("OpenAI Assistants")).toBeInTheDocument();
    expect(
      screen.getByPlaceholderText("https://api.example.com/v1/chat/completions")
        .value,
    ).toBe("");
    expect(screen.getByPlaceholderText("sk-…").value).toBe("");
  });

  it("shows the voice contact block (Web/Phone + Agent speaks first) only for voice", () => {
    render(<PanelHostedPlatform />);
    expect(screen.getByText("Web simulation (WebRTC)")).toBeInTheDocument();
    expect(screen.getByText("Agent speaks first")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Chat"));
    expect(screen.queryByText("Agent speaks first")).toBeNull();
    expect(screen.queryByText("Web simulation (WebRTC)")).toBeNull();
  });

  it("switches the voice sim to Phone and reveals Country Code + Contact Number + Inbound Calls", () => {
    render(<PanelHostedPlatform />);
    connectOnly();
    expect(screen.queryByText("Country Code")).toBeNull();
    fireEvent.click(screen.getByText("Phone"));
    expect(screen.getByText("Telephony simulation (PSTN)")).toBeInTheDocument();
    expect(screen.getByText("Country Code")).toBeInTheDocument();
    expect(screen.getByText("Contact Number")).toBeInTheDocument();
    expect(screen.getByText("Inbound Calls")).toBeInTheDocument();
  });

  it.each(["vapi", "retell"])(
    "%s locks Phone to calls from the platform to the agent",
    (platform) => {
      render(<PanelHostedPlatform platformByType={{ voice: platform }} />);
      connectOnly();
      fireEvent.click(screen.getByRole("tab", { name: "Phone" }));
      const inbound = screen.getByRole("checkbox", { name: "Inbound Calls" });
      expect(inbound).toBeChecked();
      expect(inbound).toBeDisabled();
      expect(
        screen.getByText(/The platform calls your agent's number/),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("checkbox", { name: "Agent speaks first" }),
      ).toBeEnabled();
    },
  );

  it.each(["vapi", "retell"])(
    "%s refuses a restored outbound phone draft until the user chooses inbound",
    async (platform) => {
      const draftKey = `outbound-${platform}`;
      sessionStorage.setItem(
        draftKey,
        JSON.stringify({
          platform,
          simMode: "phone",
          id: "agent_x",
          contactNumber: "4155550100",
          inboundCalls: false,
        }),
      );
      render(
        <PanelHostedPlatform
          platformByType={{ voice: platform }}
          draftKey={draftKey}
        />,
      );
      fireEvent.change(screen.getByPlaceholderText("sk-…"), {
        target: { value: "test-key" },
      });
      const saved = JSON.parse(sessionStorage.getItem(draftKey));
      expect(
        screen.getByRole("button", { name: "Run preflight" }),
      ).toBeDisabled();
      runPreflight();
      expect(
        await screen.findByText(/Outbound phone tests aren't supported/),
      ).toBeInTheDocument();
      expect(preflightHarnessJob).not.toHaveBeenCalled();
      expect(buildBtn()).toBeDisabled();
      expect(saved.inboundCalls).toBe(false);
      expect(JSON.parse(sessionStorage.getItem(draftKey))).toEqual(saved);

      const inbound = screen.getByRole("checkbox", { name: "Inbound Calls" });
      expect(inbound).not.toBeChecked();
      fireEvent.click(inbound);
      expect(inbound).toBeChecked();
      expect(inbound).toBeDisabled();
      expect(JSON.parse(sessionStorage.getItem(draftKey)).inboundCalls).toBe(
        true,
      );
      expect(
        screen.getByRole("button", { name: "Run preflight" }),
      ).toBeEnabled();
    },
  );

  it("selects Others → System prompt instead of ID/key, phone-only contact, gated on the prompt", () => {
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("Others"));
    expect(screen.getByText("System prompt")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("asst_9f2c…")).toBeNull();
    // Others has no WebRTC path — the Web/Phone header is hidden and the number
    // is required.
    expect(screen.queryByText("Web simulation (WebRTC)")).toBeNull();
    expect(screen.getByText("Contact Number")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
  });

  it("Others: a letters-only contact number never unlocks preflight", () => {
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("Others"));
    fireEvent.change(
      screen.getByPlaceholderText("You are a friendly returns agent for Acme…"),
      {
        target: { value: "You are a returns agent." },
      },
    );
    const number = screen.getByPlaceholderText(
      "Number to call for the simulation",
    );

    fireEvent.change(number, { target: { value: "abc e" } });
    expect(number).toHaveValue("");
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();

    fireEvent.change(number, { target: { value: "9258565747" } });
    expect(number).toHaveValue("9258565747");
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();
  });

  it("LiveKit on Web asks for name, URL, key, secret and prompt, and gates preflight on all five", () => {
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("LiveKit"));

    expect(screen.getByText("Web simulation (WebRTC)")).toBeInTheDocument();
    expect(screen.getByText("Phone")).toBeInTheDocument();
    expect(screen.getByText("Agent speaks first")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Enter it exactly as it appears in your LiveKit dashboard, including case.",
      ),
    ).toBeInTheDocument();

    const fields = [
      ["returns-line-agent", "returns-agent"],
      ["wss://your-project.livekit.cloud", "wss://demo.livekit.cloud"],
      ["APIxxxxxxxxxxxx", "lk-key"],
      ["secret…", "lk-secret"],
      ["You are a friendly returns agent for Acme…", "You handle returns."],
    ];
    fields.forEach(([placeholder, value]) => {
      expect(
        screen.getByRole("button", { name: "Run preflight" }),
      ).toBeDisabled();
      fireEvent.change(screen.getByPlaceholderText(placeholder), {
        target: { value },
      });
    });
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();
  });

  it("LiveKit sends key + secret write-only, name/URL/prompt as config, and stages a draft without the secret", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-lk" } });
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("LiveKit"));
    fireEvent.change(screen.getByPlaceholderText("returns-line-agent"), {
      target: { value: "returns-agent" },
    });
    fireEvent.change(
      screen.getByPlaceholderText("wss://your-project.livekit.cloud"),
      {
        target: { value: "wss://demo.livekit.cloud" },
      },
    );
    fireEvent.change(screen.getByPlaceholderText("APIxxxxxxxxxxxx"), {
      target: { value: "lk-key" },
    });
    fireEvent.change(screen.getByPlaceholderText("secret…"), {
      target: { value: "lk-secret" },
    });
    fireEvent.change(
      screen.getByPlaceholderText("You are a friendly returns agent for Acme…"),
      {
        target: { value: "You handle returns." },
      },
    );
    runPreflight();

    await waitFor(() =>
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          agent: expect.objectContaining({
            connector: "livekit",
            mode: "connect_only",
            config: {
              agent_name: "returns-agent",
              livekit_url: "wss://demo.livekit.cloud",
              target_system_prompt: "You handle returns.",
              inbound: true,
              target_speaks_first: false,
            },
            secret_refs: {},
          }),
          credential_values: {
            LIVEKIT_API_KEY: "lk-key",
            LIVEKIT_API_SECRET: "lk-secret",
          },
        }),
      ),
    );

    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/job-lk",
      ),
    );
    expect(createdBody().credential_values).toEqual({
      LIVEKIT_API_KEY: "lk-key",
      LIVEKIT_API_SECRET: "lk-secret",
    });
    const staged = useEnvironmentsStore.getState().draft;
    expect(staged).toMatchObject({
      provider: "livekit",
      agentId: "returns-agent",
    });
    expect(staged.apiKey).toBeUndefined();
    expect(staged.apiSecret).toBeUndefined();
    expect(JSON.stringify(useEnvironmentsStore.getState())).not.toContain(
      "lk-secret",
    );
  });

  it("LiveKit on Phone requires only the prompt and number, with Inbound Calls locked on", () => {
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("LiveKit"));
    fireEvent.click(screen.getByText("Phone"));

    expect(screen.getByText("Telephony simulation (PSTN)")).toBeInTheDocument();
    expect(
      screen.getByText("Check the number reaches your agent (optional)"),
    ).toBeInTheDocument();
    const inbound = screen.getByRole("checkbox", { name: "Inbound Calls" });
    expect(inbound).toBeChecked();
    expect(inbound).toBeDisabled();

    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
    fireEvent.change(
      screen.getByPlaceholderText("You are a friendly returns agent for Acme…"),
      {
        target: { value: "You handle returns." },
      },
    );
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
    fireEvent.change(
      screen.getByPlaceholderText("Number to call for the simulation"),
      {
        target: { value: "4155551234" },
      },
    );
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();
  });

  it("LiveKit on Phone sends the number and prompt, always inbound, with no LiveKit name, URL or credentials", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-lk-phone" } });
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("LiveKit"));
    fireEvent.click(screen.getByText("Phone"));
    fireEvent.change(
      screen.getByPlaceholderText("You are a friendly returns agent for Acme…"),
      {
        target: { value: "You handle returns." },
      },
    );
    fireEvent.change(
      screen.getByPlaceholderText("Number to call for the simulation"),
      {
        target: { value: "4155551234" },
      },
    );
    runPreflight();

    await waitFor(() =>
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          agent: {
            connector: "livekit",
            mode: "connect_only",
            config: {
              phone_number: "+14155551234",
              target_system_prompt: "You handle returns.",
              inbound: true,
              target_speaks_first: false,
            },
            secret_refs: {},
            call_direction: "inbound",
          },
        }),
      ),
    );
    expect(
      preflightHarnessJob.mock.calls[0][0].credential_values ?? {},
    ).toEqual({});

    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/job-lk-phone",
      ),
    );
    expect(createdBody().credential_values ?? {}).toEqual({});
  });

  it("LiveKit on Phone checks routing with all four optional fields, at preflight only", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-lk-route" } });
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByText("LiveKit"));
    fireEvent.click(screen.getByText("Phone"));
    fireEvent.change(
      screen.getByPlaceholderText("You are a friendly returns agent for Acme…"),
      {
        target: { value: "You handle returns." },
      },
    );
    fireEvent.change(
      screen.getByPlaceholderText("Number to call for the simulation"),
      {
        target: { value: "4155551234" },
      },
    );
    expect(
      screen.getByText("Check the number reaches your agent (optional)"),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText("returns-line-agent"), {
      target: { value: "returns-agent" },
    });
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
    expect(
      screen.getByText(
        "Fill all four fields to run the check, or clear them to skip it",
      ),
    ).toBeInTheDocument();
    fireEvent.change(
      screen.getByPlaceholderText("wss://your-project.livekit.cloud"),
      {
        target: { value: "wss://demo.livekit.cloud" },
      },
    );
    fireEvent.change(screen.getByPlaceholderText("APIxxxxxxxxxxxx"), {
      target: { value: "lk-key" },
    });
    fireEvent.change(screen.getByPlaceholderText("secret…"), {
      target: { value: "lk-secret" },
    });
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();
    runPreflight();

    await waitFor(() =>
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          agent: {
            connector: "livekit",
            mode: "connect_only",
            config: {
              phone_number: "+14155551234",
              target_system_prompt: "You handle returns.",
              inbound: true,
              target_speaks_first: false,
            },
            secret_refs: {},
            call_direction: "inbound",
          },
          credential_values: {
            LIVEKIT_API_KEY: "lk-key",
            LIVEKIT_API_SECRET: "lk-secret",
            LIVEKIT_URL: "wss://demo.livekit.cloud",
            LIVEKIT_AGENT_NAME: "returns-agent",
          },
        }),
      ),
    );

    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/job-lk-route",
      ),
    );
    expect(createdBody().credential_values ?? {}).toEqual({});
    expect(JSON.stringify(useEnvironmentsStore.getState())).not.toContain(
      "lk-secret",
    );
  });

  it("gates both actions until both credential fields are filled", () => {
    render(<PanelHostedPlatform />);
    connectOnly();
    expect(
      within(preflightRow()).getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
    expect(
      within(preflightRow()).getByText(
        "Preflight checks the source and credentials before building.",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("form-footer")).getByRole("button", {
        name: /Build environment/,
      }),
    ).toBeDisabled();
    expect(
      within(screen.getByTestId("form-footer")).getByText(
        "Run preflight to check your setup before building",
      ),
    ).toBeInTheDocument();

    fillCreds();
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();
    expect(buildBtn()).toBeDisabled();
  });

  it("runs preflight and builds with the key write-only, staging a redacted draft", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();

    expect(await screen.findByText("Ready to build")).toBeInTheDocument();
    expect(
      within(preflightRow()).getByText(
        "0 source files scanned · Detected: Vapi",
      ),
    ).toBeInTheDocument();
    expect(
      within(rowOf("Vapi agent")).getByText("Verified"),
    ).toBeInTheDocument();
    expect(
      within(rowOf("Vapi agent")).getByText("Agent found"),
    ).toBeInTheDocument();
    // The raw value rides write-only as credential_values; no ref is stored.
    expect(preflightHarnessJob).toHaveBeenCalledWith(
      expect.objectContaining({
        agent: expect.objectContaining({ connector: "vapi", secret_refs: {} }),
        credential_values: { VAPI_API_KEY: "sk-x" },
      }),
    );

    createHarnessJob.mockResolvedValue({ job: { job_id: "job-plat" } });
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/job-plat",
      ),
    );
    expect(createdBody().credential_values).toEqual({ VAPI_API_KEY: "sk-x" });
    const staged = useEnvironmentsStore.getState().draft;
    expect(staged).toMatchObject({
      kind: "platform",
      provider: "vapi",
      agentId: "asst_x",
      callDirection: "inbound",
    });
    // The raw key is redacted out of the staged draft and the persisted store.
    expect(staged.apiKey).toBeUndefined();
    expect("secret_refs" in staged).toBe(false);
    expect(JSON.stringify(useEnvironmentsStore.getState())).not.toContain(
      "sk-x",
    );
  });

  it("builds with the value checked by the latest preflight after an edit", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-plat" } });
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();
    await waitFor(() => expect(buildBtn()).toBeEnabled());

    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-new" },
    });
    runPreflight();
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());

    await waitFor(() => expect(createHarnessJob).toHaveBeenCalled());
    expect(createdBody().credential_values).toEqual({ VAPI_API_KEY: "sk-new" });
  });

  it("builds once for two clicks in the same tick", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockReturnValue(new Promise(() => {}));
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    const button = buildBtn();

    act(() => {
      button.click();
      button.click();
    });

    await waitFor(() => expect(createHarnessJob).toHaveBeenCalled());
    await act(async () => {});
    expect(createHarnessJob).toHaveBeenCalledTimes(1);
  });

  it("shows a failed create's message and retries it under the same key", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockRejectedValueOnce({
      error: "agent_preflight_failed",
      message: "The agent's credentials didn't pass their check",
      statusCode: 422,
    });
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "The agent's credentials didn't pass their check",
        { variant: "error" },
      ),
    );
    createHarnessJob.mockRejectedValueOnce({
      detail: "Hosted harness scheduler is unavailable",
      statusCode: 503,
    });
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());

    await waitFor(() => expect(createHarnessJob).toHaveBeenCalledTimes(2));
    const [first, retry] = createHarnessJob.mock.calls.map((call) => call[1]);
    expect(retry).toBe(first);
    // A new preflight is a new build, so it gets a new key.
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-plat" } });
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-y" },
    });
    runPreflight();
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());
    await waitFor(() => expect(createHarnessJob).toHaveBeenCalledTimes(3));
    expect(createHarnessJob.mock.calls[2][1]).not.toBe(first);
  });

  it("names the missing key in the preflight row and keeps Build environment off", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: false,
      credentials: {
        scanned_files: 0,
        detected_connectors: ["vapi"],
        requirements: [
          {
            environment_name: "VAPI_API_KEY",
            purpose: "target_provider",
            required: true,
            status: "missing",
            message:
              "Vapi key for the agent's provider is missing. Add it to connect and build.",
          },
        ],
        credential_choices: [],
        probe: [],
      },
    });
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();

    expect(
      await within(preflightRow()).findByText("Add 1 required key to continue"),
    ).toBeInTheDocument();
    expect(
      within(rowOf("VAPI_API_KEY")).getByText("Missing"),
    ).toBeInTheDocument();
    expect(
      within(preflightRow()).getByRole("button", { name: "Re-run" }),
    ).toBeEnabled();
    expect(buildBtn()).toBeDisabled();
    expect(
      within(screen.getByTestId("form-footer")).getByText(
        "Add the required keys to connect and build: VAPI_API_KEY",
      ),
    ).toBeInTheDocument();
  });

  it("LiveKit on Phone lists the routing check and says it could not finish when LiveKit is unreachable", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: false,
      credentials: {
        scanned_files: 0,
        detected_connectors: ["livekit"],
        requirements: [],
        credential_choices: [],
        probe: [
          {
            provider: "livekit_routing",
            label: "LiveKit routing",
            aliases: ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
            ok: false,
            retryable: true,
            message: "Couldn't reach LiveKit (ConnectTimeout); try again",
          },
        ],
      },
    });
    render(<PanelHostedPlatform />);
    fillLiveKitPhone();
    runPreflight();

    expect(
      await within(preflightRow()).findByText(
        "Couldn't finish the credential check, try again",
      ),
    ).toBeInTheDocument();
    expect(
      within(preflightRow()).getByText(
        "0 source files scanned · Detected: LiveKit",
      ),
    ).toBeInTheDocument();
    expect(
      within(rowOf("LiveKit routing")).getByText("Not checked"),
    ).toBeInTheDocument();
    expect(
      within(rowOf("LiveKit routing")).getByText(
        "Couldn't reach LiveKit (ConnectTimeout); try again",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
    expect(buildBtn()).toBeDisabled();
  });

  it("marks a target the provider refused as rejected, not unreachable", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: false,
      credentials: {
        scanned_files: 0,
        detected_connectors: ["vapi"],
        requirements: [],
        credential_choices: [],
        probe: [
          {
            provider: "vapi_target",
            label: "Vapi agent",
            aliases: ["VAPI_API_KEY"],
            ok: false,
            rejected: true,
            message: "Vapi rejected VAPI_API_KEY (HTTP 401)",
          },
        ],
      },
    });
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();

    expect(
      await within(preflightRow()).findByText(
        "Needs attention: 1 of 1 check failed",
      ),
    ).toBeInTheDocument();
    expect(
      within(rowOf("Vapi agent")).getByText("Rejected"),
    ).toBeInTheDocument();
  });

  it("resets a passing preflight when a credential is edited", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    render(<PanelHostedPlatform />);
    connectOnly();
    fillCreds();
    runPreflight();
    await waitFor(() => expect(buildBtn()).toBeEnabled());

    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-y" },
    });
    expect(buildBtn()).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeInTheDocument();
  });

  it("Vapi voice starts on Clone & rewire (provider_import) with a required repo, webhook paths, and web-only contact", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-vapi-import" } });
    render(<PanelHostedPlatform platformByType={{ voice: "vapi" }} />);

    expect(
      screen.getByRole("radio", { name: "Connect only" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Clone & rewire" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Environment backed" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Clone & rewire" })).toBeChecked();
    // Connect only does not show a dead GitHub repo field.
    connectOnly();
    await waitFor(() =>
      expect(
        screen.queryByPlaceholderText("https://github.com/your-org/your-agent"),
      ).toBeNull(),
    );

    fireEvent.click(screen.getByRole("radio", { name: "Clone & rewire" }));
    // Phone simulation is disabled in Clone & rewire mode.
    expect(screen.queryByRole("tab", { name: "Phone" })).toBeNull();
    expect(screen.getByText("Web simulation (WebRTC)")).toBeInTheDocument();

    fillCreds();
    // Gated until a valid repository link is entered.
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
    expect(
      screen.getByText("Add the GitHub repository link to run preflight."),
    ).toBeInTheDocument();
    type(
      "https://github.com/your-org/your-agent",
      "https://github.com/acme/vapi-tools",
    );
    type("/provider/tools", "/hooks/tools");
    type("/provider/events", "/hooks/events");
    type("tools", "tools_api");
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();

    runPreflight();
    await waitFor(() =>
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          source: {
            kind: "github",
            repository: "acme/vapi-tools",
            ref: "main",
            visibility: "public",
          },
          agent: expect.objectContaining({
            connector: "vapi",
            mode: "provider_import",
            config: {
              assistant_id: "asst_x",
              tool_path: "/hooks/tools",
              event_path: "/hooks/events",
              public_capability: "tools_api",
              inbound: true,
              target_speaks_first: false,
            },
          }),
          credential_values: { VAPI_API_KEY: "sk-x" },
        }),
      ),
    );

    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/job-vapi-import",
      ),
    );
  });

  it("Retell voice supports Environment backed without an agent ID, and keeps .env secrets write-only", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-retell-env" } });
    render(
      <PanelHostedPlatform
        platformByType={{ voice: "retell" }}
        draftKey="retell-env-backed-draft"
      />,
    );

    fireEvent.click(screen.getByRole("radio", { name: "Environment backed" }));
    await waitFor(() =>
      expect(screen.queryByPlaceholderText("agent_9f2c…")).toBeNull(),
    );
    type("sk-…", "retell-secret");
    type("https://github.com/your-org/your-agent", "acme/retell-lifecycle");
    type("alk.yaml", "deploy/alk.yaml");
    fireEvent.change(screen.getByPlaceholderText(/OPENAI_API_KEY=/), {
      target: { value: "DATABASE_SEED_KEY=top-secret-env" },
    });

    runPreflight();
    await waitFor(() =>
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          source: {
            kind: "github",
            repository: "acme/retell-lifecycle",
            ref: "main",
            visibility: "public",
          },
          agent: expect.objectContaining({
            connector: "retell",
            mode: "environment_backed",
            config: {
              lifecycle_manifest: "deploy/alk.yaml",
              inbound: true,
              target_speaks_first: false,
            },
          }),
          credential_values: {
            RETELL_API_KEY: "retell-secret",
            DATABASE_SEED_KEY: "top-secret-env",
          },
        }),
      ),
    );

    expect(sessionStorage.getItem("retell-env-backed-draft")).not.toContain(
      "top-secret-env",
    );
    await waitFor(() => expect(buildBtn()).toBeEnabled());
    fireEvent.click(buildBtn());
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/job-retell-env",
      ),
    );
    expect(JSON.stringify(useEnvironmentsStore.getState())).not.toContain(
      "top-secret-env",
    );
  });

  it("Retell chat exposes Connect only and Clone & rewire (no Environment backed)", async () => {
    preflightHarnessJob.mockResolvedValue(PASS);
    render(<PanelHostedPlatform platformByType={{ text: "retell_chat" }} />);

    expect(
      screen.getByRole("radio", { name: "Connect only" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Clone & rewire" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("radio", { name: "Environment backed" }),
    ).toBeNull();

    fireEvent.click(screen.getByRole("radio", { name: "Clone & rewire" }));
    type("agent_9f2c…", "chat_agent_1");
    type("sk-…", "retell-chat-key");
    type("https://github.com/your-org/your-agent", "acme/retell-chat-tools");

    runPreflight();
    await waitFor(() =>
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          source: {
            kind: "github",
            repository: "acme/retell-chat-tools",
            ref: "main",
            visibility: "public",
          },
          agent: expect.objectContaining({
            connector: "retell_chat",
            mode: "provider_import",
            config: { agent_id: "chat_agent_1" },
          }),
          credential_values: { RETELL_API_KEY: "retell-chat-key" },
        }),
      ),
    );
  });

  it("keeps the picked mode across platforms and leaves a LiveKit Phone pick behind", () => {
    render(<PanelHostedPlatform />);
    fireEvent.click(screen.getByRole("radio", { name: "Environment backed" }));
    fireEvent.click(screen.getByText("LiveKit"));
    fireEvent.click(screen.getByText("Phone"));
    fireEvent.click(screen.getByLabelText("Vapi"));

    expect(
      screen.getByRole("radio", { name: "Environment backed" }),
    ).toBeChecked();
    expect(screen.queryByRole("tab", { name: "Phone" })).toBeNull();
    expect(screen.getByText("Web simulation (WebRTC)")).toBeInTheDocument();
  });

  it("LiveKit and Phone (Others) stay Connect only with no mode selector and no dead GitHub repo field", async () => {
    render(<PanelHostedPlatform />);

    fireEvent.click(screen.getByText("LiveKit"));
    expect(screen.queryByRole("radio", { name: "Clone & rewire" })).toBeNull();
    await waitFor(() =>
      expect(
        screen.queryByPlaceholderText("https://github.com/your-org/your-agent"),
      ).toBeNull(),
    );
    expect(
      screen.getByText(/Hosted LiveKit runs in Connect only mode/),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByText("Others"));
    expect(screen.queryByRole("radio", { name: "Clone & rewire" })).toBeNull();
    expect(
      screen.queryByPlaceholderText("https://github.com/your-org/your-agent"),
    ).toBeNull();
    expect(
      screen.getByText(/Phone runs in Connect only mode/),
    ).toBeInTheDocument();
  });
});
