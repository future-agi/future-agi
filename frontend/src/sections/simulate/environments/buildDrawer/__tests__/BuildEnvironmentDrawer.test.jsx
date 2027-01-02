import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

const mockNavigate = vi.hoisted(() => vi.fn());
const startScan = vi.hoisted(() => vi.fn());
const scan = vi.hoisted(() => ({ data: null }));
const defaultReleases = vi.hoisted(() => [
  {
    id: "rel-1",
    digest: "sha256:" + "ab".repeat(32),
    name: "retail",
    system: true,
    parent: null,
    tools: [{ name: "get_order", description: "", mutates_state: false }],
    policy: {
      parameters: [],
      agent_rules: [{ id: "verify_first", text: "Verify first." }],
    },
    suites: [
      {
        id: "suite-1",
        digest: "sha256:" + "cd".repeat(32),
        name: "retail_base",
        scenario_count: 100,
        origins: { base: 100, specialized: 0, custom: 0 },
        policy_profile: {},
      },
    ],
    catalogue: {
      title: "Retail",
      summary: "An online clothing store.",
      channel: "chat",
      records: { orders: 38 },
      apps: [],
      example_requests: ["Where is my order?"],
    },
  },
]);
const releasesState = vi.hoisted(() => ({
  data: null,
  isLoading: false,
}));
vi.mock("src/api/agents/agentConnect", async (importOriginal) => ({
  ...(await importOriginal()),
  useStartScan: () => ({ mutate: startScan }),
  useAgentScan: (id) => {
    if (scan.data) return scan;
    if (id !== "scan-1") return { data: undefined };
    return {
      data: {
        status: "found",
        truncated: false,
        agents: [
          { name: "Support", entry: "agent.py", subfolder: "", envNames: [] },
        ],
      },
    };
  },
}));
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

const mockStartInstall = vi.hoisted(() => vi.fn());

vi.mock("src/api/integrations", () => ({
  integrationKeys: { all: ["integrations"] },
  useGitHubConnection: () => ({ data: null, isLoading: false }),
  useGitHubInstallRequest: () => ({ data: null }),
  useSourceRepositories: () => ({ data: [] }),
  useSourceBranches: () => ({ data: [] }),
  useStartGitHubInstall: () => ({ mutate: mockStartInstall }),
}));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: {
      items: [
        {
          id: "a1",
          name: "Billing line",
          modality: "voice",
          source: "vapi",
          latestLabel: "v3",
        },
        {
          id: "a2",
          name: "Returns chat",
          modality: "text",
          source: "github",
          latestLabel: null,
        },
      ],
      total: 2,
    },
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/releases", async (importOriginal) => ({
  ...(await importOriginal()),
  useHarnessReleases: () => ({
    data: releasesState.data,
    isLoading: releasesState.isLoading,
  }),
  createHarnessAdaptation: vi.fn(),
  useHarnessReleaseFit: () => ({}),
}));

vi.mock("src/api/harness/harness", () => ({
  preflightHarnessJob: vi.fn(),
  createHarnessJob: vi.fn(),
  harnessIdempotencyKey: () => "idem-test",
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
  uploadHarnessSource: vi.fn(),
}));

const { preflightHarnessJob, createHarnessJob } = await import(
  "src/api/harness/harness"
);
const { default: BuildEnvironmentDrawer } = await import(
  "../BuildEnvironmentDrawer"
);
const { resetEnvironmentsStore } = await import(
  "../../store/useEnvironmentsStore"
);

const availabilityKey = ["agents", "connect", "availability"];
const render = (props = {}, readingEnabled = true) => {
  const onClose = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (readingEnabled === null) {
    client.setQueryDefaults(availabilityKey, { enabled: false });
  } else {
    client.setQueryData(availabilityKey, { reading_enabled: readingEnabled });
  }
  onClose.enableReading = () =>
    client.setQueryData(availabilityKey, { reading_enabled: true });
  onClose.resetReading = () => {
    client.removeQueries({ queryKey: availabilityKey });
    client.setQueryDefaults(availabilityKey, { enabled: false });
  };
  const view = baseRender(
    <QueryClientProvider client={client}>
      <BuildEnvironmentDrawer open onClose={onClose} {...props} />
    </QueryClientProvider>,
  );
  onClose.rerender = (nextProps = {}) =>
    view.rerender(
      <QueryClientProvider client={client}>
        <BuildEnvironmentDrawer open onClose={onClose} {...nextProps} />
      </QueryClientProvider>,
    );
  onClose.unmount = view.unmount;
  return onClose;
};

const observeFolderInputs = () => {
  // Deduplicate by DOM node reference: portal attachment can report the same
  // connected <input> across ancestor insertions, while a transient catalog
  // input followed by the setup-layer input produces two distinct nodes.
  const mounted = new Set();
  const collect = (records) => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType !== Node.ELEMENT_NODE) continue;
        if (node.matches?.('input[type="file"][webkitdirectory]')) {
          mounted.add(node);
        }
        for (const input of node.querySelectorAll?.(
          'input[type="file"][webkitdirectory]',
        ) || []) {
          mounted.add(input);
        }
      }
    }
  };
  const observer = new MutationObserver(collect);
  observer.observe(document.body, { childList: true, subtree: true });
  return {
    get mounted() {
      return [...mounted];
    },
    flush: () => collect(observer.takeRecords()),
    reset: () => {
      observer.takeRecords();
      mounted.clear();
    },
    disconnect: () => observer.disconnect(),
  };
};

const row = (name) => screen.getByRole("listitem", { name });
const connect = (name) =>
  fireEvent.click(screen.getByRole("button", { name: `Connect ${name}` }));

beforeEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  scan.data = null;
  releasesState.data = defaultReleases;
  releasesState.isLoading = false;
  sessionStorage.clear();
  resetEnvironmentsStore();
  preflightHarnessJob.mockReset();
  createHarnessJob.mockReset();
});

describe("agent reading availability", () => {
  it("does not ask whether agent reading is on while the drawer is closed", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    baseRender(
      <QueryClientProvider client={client}>
        <BuildEnvironmentDrawer open={false} onClose={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(client.getQueryState(availabilityKey)?.fetchStatus ?? "idle").toBe(
      "idle",
    );
  });

  it("hides Code from tabs and search while leaving hosted agents available", () => {
    render({}, false);
    expect(screen.queryByRole("tab", { name: /Code/ })).toBeNull();
    expect(row("Vapi")).toBeInTheDocument();
    expect(screen.getByText(/agent reading/i)).toBeInTheDocument();
    const search = screen.getByRole("textbox", {
      name: "Search ways to connect",
    });
    for (const value of ["github", "folder"]) {
      fireEvent.change(search, { target: { value } });
      expect(screen.getByText(/No way to connect matches/)).toBeInTheDocument();
    }
  });

  it.each(["github", "upload"])(
    "rejects a disabled %s deep link before mounting a form",
    (way) => {
      const onWayChange = vi.fn();
      render({ way, onWayChange }, false);
      expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
      expect(document.querySelector('input[type="file"]')).toBeNull();
      expect(onWayChange).toHaveBeenLastCalledWith("");
    },
  );

  it("waits for availability before resuming an upload link", async () => {
    const onWayChange = vi.fn();
    const drawer = render({ way: "upload", onWayChange }, null);
    expect(document.querySelector('input[type="file"]')).toBeNull();
    expect(onWayChange).not.toHaveBeenCalled();
    // Its shape while it waits, never the start screen under it.
    expect(screen.getByTestId("build-resume-skeleton")).toBeInTheDocument();
    expect(screen.queryByText("Build from code")).toBeNull();
    drawer.enableReading();
    expect(
      await screen.findByRole("button", { name: "Continue" }),
    ).toBeDisabled();
  });

  it("never mounts the catalog folder input while resuming an upload link", async () => {
    const inputs = observeFolderInputs();
    try {
      const drawer = render({ way: "upload" }, null);
      inputs.flush();
      expect(inputs.mounted).toHaveLength(0);
      drawer.enableReading();
      await screen.findByTestId("connect-upload-dropzone");
      inputs.flush();
      expect(inputs.mounted).toHaveLength(1);
      expect(inputs.mounted[0].isConnected).toBe(true);
      drawer.unmount();
      inputs.reset();

      const cached = render({ way: "upload" }, true);
      await screen.findByTestId("connect-upload-dropzone");
      inputs.flush();
      expect(inputs.mounted).toHaveLength(1);
      expect(inputs.mounted[0].isConnected).toBe(true);

      fireEvent.click(
        screen.getByRole("button", { name: "Back to build environment" }),
      );
      await waitFor(() =>
        expect(
          screen
            .getByTestId("connect-upload-folder")
            .parentElement.querySelector('input[type="file"][webkitdirectory]'),
        ).not.toBeNull(),
      );
      cached.unmount();
    } finally {
      inputs.disconnect();
    }
  });

  it("never mounts the catalog folder input while resuming a ready environment link", async () => {
    const inputs = observeFolderInputs();
    try {
      releasesState.data = undefined;
      releasesState.isLoading = true;
      const drawer = render({ way: "world:rel-1:start" }, null);
      inputs.flush();
      expect(inputs.mounted).toHaveLength(0);

      releasesState.data = defaultReleases;
      releasesState.isLoading = false;
      drawer.enableReading();
      expect(
        await screen.findByRole("tab", { name: "Use with my agent" }),
      ).toBeVisible();
      inputs.flush();
      expect(inputs.mounted).toHaveLength(0);

      fireEvent.click(
        screen.getByRole("button", { name: "Back to build environment" }),
      );
      await waitFor(() =>
        expect(
          screen
            .getByTestId("connect-upload-folder")
            .parentElement.querySelector('input[type="file"][webkitdirectory]'),
        ).not.toBeNull(),
      );
      drawer.unmount();
    } finally {
      inputs.disconnect();
    }
  });

  it("resets resume state on close so reopening an upload link stays covered", async () => {
    const inputs = observeFolderInputs();
    try {
      const drawer = render({ way: "" }, true);
      expect(
        screen
          .getByTestId("connect-upload-folder")
          .parentElement.querySelector('input[type="file"][webkitdirectory]'),
      ).not.toBeNull();

      drawer.rerender({ open: false, way: null });
      await waitFor(() =>
        expect(screen.queryByTestId("connect-upload-folder")).toBeNull(),
      );
      drawer.resetReading();
      inputs.reset();

      drawer.rerender({ open: true, way: "upload" });
      inputs.flush();
      expect(inputs.mounted).toHaveLength(0);
      drawer.enableReading();
      await screen.findByTestId("connect-upload-dropzone");
      inputs.flush();
      expect(inputs.mounted).toHaveLength(1);
      expect(inputs.mounted[0].isConnected).toBe(true);
      drawer.unmount();
    } finally {
      inputs.disconnect();
    }
  });

  it("opens the persisted connection sidebar inside the ready world", async () => {
    window.history.replaceState({}, "", "/");
    render({}, false);
    fireEvent.click(screen.getByRole("button", { name: "Open Retail" }));
    const worldTab = screen.getByRole("tab", { name: "Use with my agent" });
    fireEvent.click(
      screen.getByRole("button", { name: "Connect a new agent" }),
    );
    expect(
      await screen.findByRole("button", { name: "Connect Retell AI" }),
    ).toBeVisible();
    expect(screen.queryByRole("tab", { name: /Code/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect Vapi" })).toBeNull();
    expect(
      screen.getByText("Vapi chat agents can't be connected yet."),
    ).toBeVisible();
    // Modal accessibility hides the background from interaction, but its
    // pixels must remain visible under the incoming slide.
    expect(worldTab).toBeVisible();
    window.history.replaceState({}, "", "/");
  });

  it("uploads, scans, picks and builds with reading enabled", async () => {
    const { uploadHarnessSource } = await import("src/api/harness/harness");
    uploadHarnessSource.mockResolvedValue({ source_id: "src-1" });
    startScan.mockImplementation((_source, handlers) =>
      handlers.onSuccess({ id: "scan-1" }),
    );
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: true,
      credentials: { scanned_files: 1, requirements: [], probe: [] },
    });
    createHarnessJob.mockResolvedValue({ job: { job_id: "job-1" } });
    render();
    // The folder drop zone uploads and reads the folder, then the upload
    // opens on the agents it found.
    const file = new File(["pass"], "agent.py");
    Object.defineProperty(file, "webkitRelativePath", {
      value: "support/agent.py",
    });
    fireEvent.change(
      document.querySelector('input[type="file"][webkitdirectory]'),
      { target: { files: [file] } },
    );
    const source = { kind: "archive", archive_artifact_id: "src-1" };
    await waitFor(() =>
      expect(startScan).toHaveBeenCalledWith(source, expect.any(Object)),
    );
    expect(uploadHarnessSource).toHaveBeenCalledTimes(1);
    fireEvent.click(
      within(await screen.findByTestId("found-agent-Support")).getByRole(
        "radio",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    await screen.findByText("Ready to build");
    fireEvent.click(
      screen.getByRole("button", { name: "Connect and build environment" }),
    );
    await waitFor(() => expect(createHarnessJob).toHaveBeenCalled());
    expect(createHarnessJob.mock.calls[0][0].source).toMatchObject(source);
  });

  it("keeps Connect and build environment in the bottom footer with preflight above it", async () => {
    const { uploadHarnessSource } = await import("src/api/harness/harness");
    uploadHarnessSource.mockResolvedValue({ source_id: "src-1" });
    startScan.mockImplementation((_source, handlers) =>
      handlers.onSuccess({ id: "scan-1" }),
    );
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: true,
      credentials: { scanned_files: 1, requirements: [], probe: [] },
    });
    render();
    const file = new File(["pass"], "agent.py");
    Object.defineProperty(file, "webkitRelativePath", {
      value: "support/agent.py",
    });
    fireEvent.change(
      document.querySelector('input[type="file"][webkitdirectory]'),
      { target: { files: [file] } },
    );
    fireEvent.click(
      within(await screen.findByTestId("found-agent-Support")).getByRole(
        "radio",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    const card = screen.getByTestId("form-card");
    const footer = within(card).getByTestId("form-footer");
    const build = screen.getByRole("button", {
      name: "Connect and build environment",
    });
    expect(footer).toContainElement(build);
    expect(card.lastElementChild).toBe(footer);

    const preflight = within(card).getByTestId("preflight-row");
    expect(footer).not.toContainElement(preflight);
    const follows = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const sourceLine = within(card).getByTestId("form-source-line");
    const name = within(card).getByPlaceholderText("Support agent");
    expect(follows(sourceLine, name)).toBe(true);
    expect(follows(name, preflight)).toBe(true);
    expect(follows(preflight, footer)).toBe(true);

    fireEvent.click(
      within(preflight).getByRole("button", { name: "Run preflight" }),
    );
    await within(card).findByText("Ready to build");
    expect(follows(within(card).getByTestId("preflight-row"), footer)).toBe(
      true,
    );
    expect(build).toBeEnabled();
  });
});

describe("BuildEnvironmentDrawer catalog", () => {
  it("opens on the live ways in, Code first", () => {
    render();
    expect(screen.getByText("Build environment")).toBeInTheDocument();
    for (const name of ["Connect your agent", "Your agents"]) {
      expect(screen.getByRole("heading", { name })).toBeInTheDocument();
    }
    expect(
      screen.queryByRole("heading", { name: "Use a prebuilt world" }),
    ).toBeNull();
    expect(screen.getByRole("tab", { name: /Code 2/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(row("GitHub")).toBeInTheDocument();
    expect(screen.queryByRole("listitem", { name: "Vapi" })).toBeNull();
  });

  it("lists each tab's ways", () => {
    render();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms 2/ }));
    expect(row("Vapi")).toBeInTheDocument();
    expect(row("Retell AI")).toBeInTheDocument();
    expect(screen.queryByRole("listitem", { name: "ElevenLabs" })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: /Other ways 5/ }));
    expect(row("LiveKit project")).toBeInTheDocument();
    expect(row("Phone number")).toBeInTheDocument();
    expect(row("Chat endpoint")).toBeInTheDocument();
    expect(row("Remote CUA endpoint")).toBeInTheDocument();
    expect(row("Website URL (URL-to-Gym)")).toBeInTheDocument();
    expect(
      screen.queryByRole("listitem", { name: "Agent endpoint" }),
    ).toBeNull();
  });

  it("offers Connect only where the build API can build, named for the way", () => {
    render();
    expect(
      screen.getByRole("button", { name: "Connect GitHub" }),
    ).toBeInTheDocument();
    expect(within(row("GitHub")).queryByText("UI only")).toBeNull();
  });

  it("searches across every tab and says when nothing matches", () => {
    render();
    const search = screen.getByRole("textbox", {
      name: "Search ways to connect",
    });
    fireEvent.change(search, { target: { value: "retell" } });
    expect(row("Retell AI")).toBeInTheDocument();
    expect(screen.queryByRole("listitem", { name: "GitHub" })).toBeNull();
    fireEvent.change(search, { target: { value: "nothing-like-this" } });
    expect(screen.getByText(/No way to connect matches/)).toBeInTheDocument();
  });

  it("lists the published ready environments, each card one way in", () => {
    render();
    const card = screen.getByRole("listitem", { name: "Retail" });
    expect(card).toHaveTextContent("100 tasks · Not locked");
    expect(within(card).getAllByRole("button")).toHaveLength(1);
    expect(
      within(card).getByRole("button", { name: "Open Retail" }),
    ).toBeEnabled();
    expect(screen.queryByText("SaaS sandbox")).toBeNull();
    expect(screen.queryByText("UI only")).toBeNull();
  });

  it("lists the connected agents, filtered by type", () => {
    render();
    expect(row("Billing line")).toHaveTextContent("Vapi · v3");
    expect(row("Returns chat")).toHaveTextContent("GitHub · No version yet");
    fireEvent.click(screen.getByRole("button", { name: /^Voice 1/ }));
    expect(screen.queryByRole("listitem", { name: "Returns chat" })).toBeNull();
  });

  it("shows Build from code and From your container image by default, and hides container images when disabled", () => {
    const first = render();
    const fromCodeRow = row("Build from code");
    expect(within(fromCodeRow).queryByText("UI only")).toBeNull();
    expect(
      within(fromCodeRow).getByRole("button", { name: "Open setup" }),
    ).toBeEnabled();
    const imageRow = row("From your container image");
    expect(within(imageRow).queryByText("UI only")).toBeNull();
    expect(
      within(imageRow).getByRole("button", { name: "Inspect an image" }),
    ).toBeEnabled();
    first.unmount();

    // docker-entrypoint.sh writes "" for unset vars; treat empty as default-on.
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_CONTAINER_IMAGE_WORLDS_ENABLED: "",
    };
    const emptyRuntime = render();
    expect(row("From your container image")).toBeInTheDocument();
    emptyRuntime.unmount();

    window.__FUTURE_AGI_CONFIG__ = {
      VITE_CONTAINER_IMAGE_WORLDS_ENABLED: "false",
    };
    render();
    expect(row("Build from code")).toBeInTheDocument();
    expect(
      screen.queryByRole("listitem", { name: "From your container image" }),
    ).toBeNull();
  });

  it("ignores container-image deep links while CONTAINER_IMAGE_WORLDS_ENABLED is off", () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_CONTAINER_IMAGE_WORLDS_ENABLED: "false",
    };
    const onWayChange = vi.fn();
    render({ way: "container-image", onWayChange });
    expect(screen.queryByText("World from your image")).toBeNull();
    expect(onWayChange).toHaveBeenLastCalledWith("");
  });

  it("closes from its own close button", () => {
    const onClose = render();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("BuildEnvironmentDrawer setup", () => {
  it("goes back to the tab it was opened from", () => {
    render();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));
    connect("Vapi");
    fireEvent.click(
      screen.getByRole("button", { name: "Back to build environment" }),
    );
    expect(
      screen.getByRole("tab", { name: /Hosted platforms/ }),
    ).toHaveAttribute("aria-selected", "true");
  });

  it("has a back arrow to the list, and an X that closes and keeps the draft", async () => {
    sessionStorage.clear();
    const key = "environments.build.github.flow";
    const draft = { stage: "pick", link: "https://github.com/acme/agent" };
    sessionStorage.setItem(key, JSON.stringify(draft));
    const onClose = render();
    connect("GitHub");
    fireEvent.click(
      screen.getByRole("button", { name: "Back to build environment" }),
    );
    expect(row("GitHub")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.queryByText("Paste a repo link")).not.toBeInTheDocument(),
    );
    connect("GitHub");
    // A click outside never closes it.
    fireEvent.mouseDown(document.querySelector(".MuiBackdrop-root"));
    fireEvent.click(document.querySelector(".MuiBackdrop-root"));
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: /Discard/ })).toBeNull();
    expect(JSON.parse(sessionStorage.getItem(key))).toMatchObject(draft);

    // Discard changes asks first (Cancel focused), then drops the draft and closes.
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    const asked = await screen.findByRole("dialog", {
      name: /Discard changes/,
    });
    expect(within(asked).getByRole("button", { name: "Cancel" })).toHaveFocus();
    fireEvent.click(within(asked).getByRole("button", { name: "Discard" }));
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("asks before closing a setup that keeps no draft, once it is typed in", async () => {
    const onClose = render();
    fireEvent.click(screen.getByRole("button", { name: "Build from scratch" }));
    fireEvent.click(await screen.findByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);

    // This parent never closes it, so the setup stays (it resets only once slid shut).
    const [field] = await screen.findAllByRole("textbox");
    fireEvent.change(field, { target: { value: "A support desk" } });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    const dialog = (
      await screen.findByText("Discard this environment?")
    ).closest("[role='dialog']");
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toHaveFocus();
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(within(dialog).getByRole("button", { name: "Discard" }));
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("says which way it is on, and reopens it with what was typed but no key", () => {
    const onWayChange = vi.fn();
    const first = render({ way: "", onWayChange });
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));
    connect("Vapi");
    expect(onWayChange).toHaveBeenLastCalledWith("vapi");
    fireEvent.change(screen.getByPlaceholderText("asst_9f2c…"), {
      target: { value: "asst_kept" },
    });
    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-never-saved" },
    });
    expect(JSON.stringify(sessionStorage)).not.toContain("sk-never-saved");
    first.unmount();

    render({ way: "vapi" });
    expect(screen.getByPlaceholderText("asst_9f2c…")).toHaveValue("asst_kept");
    expect(screen.getByPlaceholderText("sk-…")).toHaveValue("");
  });

  const chooseScannedAgent = (way, entries, name, overrides = {}) => {
    const source = {
      kind: "github",
      repository: "acme/agent",
      ref: "main",
      visibility: "public",
    };
    scan.data = {
      status: "found",
      commitSha: "a".repeat(40),
      agents: entries.map((entry) => ({
        name: entry,
        entry: `${entry}.py`,
        subfolder: "",
        envNames: [],
      })),
      ...overrides,
    };
    sessionStorage.setItem(
      `environments.build.${way}.flow`,
      JSON.stringify({
        stage: "agents",
        mode: "link",
        link: "acme/agent",
        linkBranch: "main",
        scanId: "scan-1",
        scanSource: source,
        folder: { name: "agents", files: 2, sourceId: "archive-1" },
      }),
    );
    render({ way });
    fireEvent.click(
      within(screen.getByTestId(`found-agent-${name}`)).getByRole("radio"),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
    return screen.getByRole("button", { name: "Run preflight" });
  };

  it.each([
    ["upload", "billing"],
    ["upload", "support"],
    ["github", "billing"],
  ])(
    "runs preflight for a %s build of %s when another agent shares the source",
    async (way, name) => {
      preflightHarnessJob.mockResolvedValue({
        ready_to_submit: true,
        credentials: { scanned_files: 2, requirements: [], probe: [] },
      });
      const preflight = chooseScannedAgent(way, ["support", "billing"], name);
      expect(preflight).toBeEnabled();
      expect(screen.queryByText(/single agent/i)).not.toBeInTheDocument();
      fireEvent.click(preflight);
      await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(1));
      expect(preflightHarnessJob).toHaveBeenCalledWith(
        expect.objectContaining({
          metadata: expect.objectContaining({ agent_entry: `${name}.py` }),
        }),
      );
    },
  );

  it.each(["upload", "github"])(
    "picks neither of two agents a fresh %s scan finds, then builds the one picked with its own keys",
    async (way) => {
      startScan.mockClear();
      startScan.mockImplementation((_source, handlers) =>
        handlers.onSuccess({ id: "scan-1" }),
      );
      scan.data = {
        status: "found",
        truncated: false,
        commitSha: "a".repeat(40),
        agents: [
          {
            name: "support",
            entry: "support.py",
            subfolder: "",
            envNames: ["SUPPORT_API_KEY"],
            requiredEnvNames: ["SUPPORT_API_KEY"],
          },
          {
            name: "billing",
            entry: "billing.py",
            subfolder: "",
            envNames: ["BILLING_API_KEY"],
            requiredEnvNames: ["BILLING_API_KEY"],
          },
        ],
      };
      sessionStorage.setItem(
        `environments.build.${way}.flow`,
        JSON.stringify({
          stage: "pick",
          mode: "link",
          link: "acme/agent",
          linkBranch: "main",
          folder: { name: "agents", files: 2, sourceId: "archive-1" },
        }),
      );
      preflightHarnessJob.mockResolvedValue({
        ready_to_submit: true,
        credentials: { scanned_files: 2, requirements: [], probe: [] },
      });
      createHarnessJob.mockReturnValue(new Promise(() => {}));
      render({ way });

      await screen.findByTestId("found-agent-billing");
      expect(startScan).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("found-agent-support")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
      expect(screen.getByRole("radio", { name: "billing" })).not.toBeChecked();
      expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
      expect(screen.getByText("Pick the agent to connect")).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Run preflight" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: /Connect and build environment/ }),
      ).not.toBeInTheDocument();

      fireEvent.click(
        within(screen.getByTestId("found-agent-billing")).getByRole("radio"),
      );
      fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

      expect(
        within(screen.getByTestId("env-row-BILLING_API_KEY")).getByTestId(
          "required-mark",
        ),
      ).toHaveTextContent("*");
      expect(screen.queryByTestId("env-row-SUPPORT_API_KEY")).toBeNull();
      fireEvent.change(screen.getByTestId("env-value-BILLING_API_KEY"), {
        target: { value: "sk-billing" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
      await screen.findByText("Ready to build");
      expect(preflightHarnessJob).toHaveBeenCalledTimes(1);
      expect(preflightHarnessJob.mock.calls[0][0].metadata.agent_entry).toBe(
        "billing.py",
      );

      fireEvent.click(
        screen.getByRole("button", { name: /Connect and build environment/ }),
      );
      await waitFor(() => expect(createHarnessJob).toHaveBeenCalledOnce());
      const created = createHarnessJob.mock.calls[0][0];
      expect(created.metadata.agent_entry).toBe("billing.py");
      expect(created.credential_values).toEqual({
        BILLING_API_KEY: "sk-billing",
      });
    },
  );

  it.each(["upload", "github"])(
    "allows a %s build for the sole scanned entry",
    (way) => {
      expect(chooseScannedAgent(way, ["support"], "support")).toBeEnabled();
    },
  );

  it("allows a github build when two agents live in separate subfolders and sends source.subfolder", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: true,
      credentials: { scanned_files: 2, requirements: [], probe: [] },
    });
    const preflight = chooseScannedAgent(
      "github",
      ["support", "billing"],
      "billing",
      {
        agents: [
          {
            name: "support",
            entry: "agents/support/agent.py",
            subfolder: "agents/support",
            envNames: [],
          },
          {
            name: "billing",
            entry: "agents/billing/agent.py",
            subfolder: "agents/billing",
            envNames: [],
          },
        ],
      },
    );
    expect(preflight).toBeEnabled();
    fireEvent.click(preflight);
    await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(1));
    expect(preflightHarnessJob).toHaveBeenCalledWith(
      expect.objectContaining({
        source: expect.objectContaining({
          kind: "github",
          repository: "acme/agent",
          subfolder: "agents/billing",
        }),
        metadata: expect.objectContaining({
          agent_entry: "agents/billing/agent.py",
        }),
      }),
    );
  });

  it("runs preflight for a github agent that shares its subfolder, sending its entry", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: true,
      credentials: { scanned_files: 2, requirements: [], probe: [] },
    });
    const preflight = chooseScannedAgent(
      "github",
      ["support", "billing"],
      "billing",
      {
        agents: [
          {
            name: "support",
            entry: "agents/shared/support.py",
            subfolder: "agents/shared",
            envNames: [],
          },
          {
            name: "billing",
            entry: "agents/shared/billing.py",
            subfolder: "agents/shared",
            envNames: [],
          },
        ],
      },
    );
    expect(preflight).toBeEnabled();
    fireEvent.click(preflight);
    await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(1));
    expect(preflightHarnessJob).toHaveBeenCalledWith(
      expect.objectContaining({
        source: expect.objectContaining({ subfolder: "agents/shared" }),
        metadata: expect.objectContaining({
          agent_entry: "agents/shared/billing.py",
        }),
      }),
    );
  });

  it.each(["upload", "github"])(
    "goes back from a picked %s agent to the agents it found",
    (way) => {
      chooseScannedAgent(way, ["support", "billing"], "billing");
      fireEvent.click(
        screen.getByRole("button", { name: "Back to the agents we found" }),
      );
      expect(screen.getByTestId("found-agent-support")).toBeInTheDocument();
      expect(screen.getByTestId("found-agent-billing")).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Run preflight" }),
      ).not.toBeInTheDocument();
    },
  );

  it("keeps the agents a way found when it is picked again", () => {
    chooseScannedAgent("github", ["support"], "support");
    fireEvent.click(
      screen.getByRole("button", { name: "Back to the agents we found" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Back to build environment" }),
    );
    connect("GitHub");
    expect(
      JSON.parse(sessionStorage.getItem("environments.build.github.flow")),
    ).toMatchObject({ scanId: "scan-1" });
  });

  it.each([
    ["upload", "Connect the uploaded folder anyway"],
    ["github", "Not in the list? Name its folder"],
  ])(
    "preflights and builds a manual %s source after an empty scan",
    async (way, label) => {
      scan.data = { status: "found", agents: [] };
      sessionStorage.setItem(
        `environments.build.${way}.flow`,
        JSON.stringify({
          stage: "agents",
          mode: "link",
          link: "acme/agent",
          linkBranch: "main",
          scanId: "scan-1",
          scanSource: {
            kind: "github",
            repository: "acme/agent",
            ref: "main",
            visibility: "public",
          },
          folder: { name: "agents", files: 2, sourceId: "archive-1" },
        }),
      );
      preflightHarnessJob.mockResolvedValue({
        ready_to_submit: true,
        credentials: { scanned_files: 2, requirements: [], probe: [] },
      });
      createHarnessJob.mockReturnValue(new Promise(() => {}));
      render({ way });
      fireEvent.click(screen.getByText(label));
      fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
      fireEvent.change(screen.getByPlaceholderText("Support agent"), {
        target: { value: "Manual agent" },
      });
      const preflight = screen.getByRole("button", { name: "Run preflight" });
      expect(preflight).toBeEnabled();
      fireEvent.click(preflight);
      await screen.findByText("Ready to build");
      fireEvent.click(
        screen.getByRole("button", { name: /Connect and build environment/ }),
      );
      await waitFor(() => expect(createHarnessJob).toHaveBeenCalledOnce());
      const { source } = preflightHarnessJob.mock.calls[0][0];
      expect(source).toMatchObject(
        way === "upload"
          ? { kind: "archive", archive_artifact_id: "archive-1" }
          : { kind: "github", repository: "acme/agent" },
      );
      expect(createHarnessJob.mock.calls[0][0].source).toEqual(source);
    },
  );

  it("allows a build from a truncated scan", () => {
    expect(
      chooseScannedAgent("upload", ["support"], "support", { truncated: true }),
    ).toBeEnabled();
  });

  it("reopens GitHub on its details with the name, and asks for values again", () => {
    sessionStorage.setItem(
      "environments.build.github.form",
      JSON.stringify({
        picked: {
          source: { repository: "acme/agent", ref: "main" },
          entry: "agent.py",
          envNames: ["ANTHROPIC_API_KEY"],
          name: "acme",
        },
        form: {
          name: "kept name",
          extra: [],
          egress: "",
          secretFiles: [],
          scenarioCount: 5,
          observabilityEnabled: false,
        },
      }),
    );
    render({ way: "github" });
    expect(screen.getByTestId("build-files")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Select Knowledge Base" }),
    ).toBeEnabled();
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeEnabled();
    expect(screen.getByDisplayValue("kept name")).toBeInTheDocument();
    expect(
      screen.getByText("acme/agent at main · agent.py"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("0 of 1 set", { exact: false }),
    ).toBeInTheDocument();
  });

  it("can attach supporting files after choosing an agent code folder", () => {
    sessionStorage.setItem(
      "environments.build.upload.form",
      JSON.stringify({
        picked: {
          folderName: "support-agent",
          source: { archive_artifact_id: "archive-1" },
          entry: "agent.py",
          envNames: [],
          name: "Support",
        },
        form: { name: "Support" },
      }),
    );
    render({ way: "upload" });
    expect(screen.getByDisplayValue("Support")).toBeInTheDocument();
    expect(screen.getByTestId("build-files")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Select Knowledge Base" }),
    ).toBeEnabled();
  });

  it("titles a restored ZIP upload with no kind Upload a ZIP", () => {
    sessionStorage.setItem(
      "environments.build.upload.form",
      JSON.stringify({
        picked: {
          folderName: "data-analyst-agent.zip",
          source: { archive_artifact_id: "archive-1" },
          entry: "agent.py",
          envNames: [],
          name: "Support",
        },
        form: { name: "Support" },
      }),
    );
    render({ way: "upload" });
    expect(screen.getByText("Upload a ZIP")).toBeInTheDocument();
    expect(screen.queryByText("Upload a folder or ZIP")).toBeNull();
    expect(
      screen.getByText("data-analyst-agent.zip · agent.py"),
    ).toBeInTheDocument();
  });

  it("starts a way afresh when it is picked from the list", () => {
    sessionStorage.setItem(
      "environments.build.vapi.form",
      JSON.stringify({ id: "asst_stale" }),
    );
    render();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));
    connect("Vapi");
    expect(screen.getByPlaceholderText("asst_9f2c…")).toHaveValue("");
  });

  it("opens a way's setup in the drawer, and its close goes back to the list", () => {
    const onClose = render();
    connect("GitHub");
    expect(screen.getByText("Paste a repo link")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Continue/ })).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Back to build environment" }),
    );
    expect(row("GitHub")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("installs the GitHub App in its own window, staying in this drawer", () => {
    const popup = { location: {}, closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(popup);
    render();
    connect("GitHub");
    fireEvent.click(screen.getByRole("button", { name: "Install GitHub App" }));

    expect(open).toHaveBeenCalledTimes(1);
    act(() =>
      mockStartInstall.mock.lastCall[1].onSuccess({
        data: { result: { install_url: "https://github.com/apps/x/new" } },
      }),
    );
    expect(popup.location.href).toBe("https://github.com/apps/x/new");
    expect(JSON.stringify(mockNavigate.mock.calls)).not.toContain(
      "integrations",
    );
    expect(screen.getByText(/Finish in the GitHub window/)).toBeInTheDocument();
    open.mockRestore();
  });

  it("opens Vapi on the prod form, without the type and platform pickers", () => {
    render();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));
    connect("Vapi");
    expect(screen.getByTestId("build-files")).toBeInTheDocument();
    expect(screen.getByText("Vapi API key")).toBeInTheDocument();
    expect(screen.queryByText("Agent type")).toBeNull();
    expect(screen.queryByText("Platform")).toBeNull();
  });

  it("can't be closed while the build is being created", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: true,
      credentials: { scanned_files: 3, requirements: [], probe: [] },
    });
    createHarnessJob.mockReturnValue(new Promise(() => {}));
    const onClose = render();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));
    connect("Vapi");
    fireEvent.click(screen.getByRole("radio", { name: "Connect only" }));
    fireEvent.change(screen.getByPlaceholderText("asst_9f2c…"), {
      target: { value: "asst_1" },
    });
    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-test" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    await screen.findByText("Ready to build");
    fireEvent.click(screen.getByRole("button", { name: /Build environment/ }));
    await screen.findByText("Building the environment…");
    expect(
      screen.getByRole("button", { name: "Back to build environment" }),
    ).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("presentation"), { key: "Escape" });
    await waitFor(() =>
      expect(screen.getByText("Vapi API key")).toBeInTheDocument(),
    );
    expect(onClose).not.toHaveBeenCalled();
  });
});
