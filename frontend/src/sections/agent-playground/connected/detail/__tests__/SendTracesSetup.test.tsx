import PropTypes from "prop-types";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import {
  AUTO_TRACER_LANGUAGES,
  autoTracerSnippets,
  codingAgentPrompt,
  mapObserveProjectOptions,
  nextAvailableSlug,
  observeSlugOf,
  simulationTracesCopy,
} from "../autoTracerCatalog";
import LinkTracingProjectPanel from "../LinkTracingProjectPanel";
import SendTracesSetup from "../SendTracesSetup";

const mockDraftPrAvailable = vi.hoisted(() => ({ value: false }));
const mockDraftPrMutate = vi.fn();
const mockSdkUrls = vi.hoisted(() => ({
  value: null as { apiUrl: string; tracesUrl: string } | null,
}));

vi.mock("src/hooks/useSdkUrls", () => ({
  useSdkUrls: () => mockSdkUrls.value,
}));

vi.mock("src/api/agents/agentDetail", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("src/api/agents/agentDetail")>();
  return {
    ...actual,
    isTracingPrAvailable: () => mockDraftPrAvailable.value,
    useOpenTracingPr: () => ({ mutate: mockDraftPrMutate, isPending: false }),
  };
});

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    project: { getCodeBlockTracer: "/tracer/project/project_sdk_code/" },
  },
}));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

vi.mock("react-syntax-highlighter", () => {
  const Prism = ({ children }: { children?: ReactNode }) => (
    <pre>{children}</pre>
  );
  Prism.propTypes = { children: PropTypes.node };
  return { Prism };
});

const SDK_PAYLOAD = {
  installation_guide: {
    Python: "pip install fi-instrumentation-otel",
    TypeScript: "npm install @futureagi/instrumentation",
  },
  keys: {
    Python: 'os.environ["FI_API_KEY"] = "YOUR_FI_API_KEY"',
    TypeScript: 'process.env.FI_API_KEY = "YOUR_FI_API_KEY"',
  },
  project_add_code: {
    Python: 'register(project_name="FUTURE_AGI")',
    TypeScript: 'register({ projectName: "FUTURE_AGI" })',
  },
  instruments: {},
};

const renderSetup = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SendTracesSetup
        projectName="refund-bot"
        agentId="a-1"
        agentKind="source"
        source="github"
        canEdit
        hasLinkedProject
        {...props}
      />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  mockDraftPrAvailable.value = false;
  mockSdkUrls.value = null;
  mockDraftPrMutate.mockReset();
  enqueueSnackbar.mockReset();
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.get).mockResolvedValue({ data: { result: SDK_PAYLOAD } });
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
    configurable: true,
  });
});

describe("autoTracerCatalog helpers", () => {
  it("slugifies agent names and picks the first available -2/-3 suffix", () => {
    expect(observeSlugOf("Northwind Pharmacy (US)")).toBe(
      "northwind-pharmacy-us",
    );
    expect(observeSlugOf("   ")).toBe("agent");
    expect(nextAvailableSlug("support", ["support", "support-2"])).toBe(
      "support-3",
    );
  });

  it("sorts current project first, unlinked projects alphabetically, then other-agent projects", () => {
    const sorted = mapObserveProjectOptions(
      [
        {
          id: "p-other",
          name: "alpha-owned",
          linked_agent: { id: "a-2", name: "Beta" },
        },
        { id: "p-z", name: "zebra", linked_agent: null },
        { id: "p-a", name: "aardvark", linked_agent: null },
        {
          id: "p-mine",
          name: "my-proj",
          linked_agent: { id: "a-1", name: "Mine" },
        },
      ],
      "a-1",
    );
    expect(sorted.map((o) => o.id)).toEqual([
      "p-mine",
      "p-a",
      "p-z",
      "p-other",
    ]);
  });

  it("returns honest simulation traces copy per Decision #4 (never claims endpoint calls are tagged or excluded)", () => {
    expect(
      simulationTracesCopy({
        agentKind: "source",
        source: "github",
        projectName: "refund-bot",
      }),
    ).toBe("Simulation runs aren't sent here; each keeps its own traces.");

    const endpointCopy = simulationTracesCopy({
      agentKind: "endpoint",
      source: "phone",
      projectName: "phone-line",
    });
    expect(endpointCopy).toBe(
      "Our simulated calls reach its live deployment, so they show up in phone-line too.",
    );
    expect(endpointCopy).not.toMatch(/tagged as simulated|kept out/i);
  });

  it("POSIX single-quotes shell tokens and JSON-quotes project names against shell/prompt injection", () => {
    const hostile = "bot\"$(whoami)`id`;rm -rf /'x\ninjected";
    const snippets = autoTracerSnippets({
      language: "python",
      project: hostile,
      instrumentorPackage: "pkg;evil",
      entry: "run$(id).py",
    });
    expect(snippets.keys).toContain(
      `export FI_PROJECT_NAME='bot"$(whoami)\`id\`;rm -rf /'\\''xinjected'`,
    );
    expect(snippets.keys).not.toContain("\ninjected");
    expect(snippets.install).toBe(
      `pip install -U "fi-instrumentation-otel>=1.5.0" 'pkg;evil'`,
    );
    expect(snippets.start).toBe("fi-instrument python 'run$(id).py'");

    const prompt = codingAgentPrompt({ project: hostile, snippets });
    expect(prompt).toContain(
      JSON.stringify("bot\"$(whoami)`id`;rm -rf /'xinjected"),
    );
    expect(prompt).not.toContain("\ninjected");
  });

  it("names a self-hosted install's API and collector in every language's keys and in the prompt", () => {
    const sdkUrls = {
      apiUrl: "https://fi.acme.test",
      tracesUrl: "https://otlp.acme.test",
    };
    for (const { value } of AUTO_TRACER_LANGUAGES) {
      const { keys } = autoTracerSnippets({ language: value, sdkUrls });
      expect(keys).toContain("export FI_BASE_URL='https://fi.acme.test'");
      expect(keys).toContain("export FI_TRACES_URL='https://otlp.acme.test'");
    }
    const snippets = autoTracerSnippets({ sdkUrls });
    expect(codingAgentPrompt({ project: "bot", snippets, sdkUrls })).toContain(
      'Set FI_BASE_URL to "https://fi.acme.test" and FI_TRACES_URL to "https://otlp.acme.test"',
    );
  });

  it("leaves the URLs out on Cloud, where traceAI's default is right", () => {
    const snippets = autoTracerSnippets({ language: "node" });
    expect(snippets.keys).not.toMatch(/FI_BASE_URL|FI_TRACES_URL/);
    expect(codingAgentPrompt({ project: "bot", snippets })).not.toMatch(
      /FI_BASE_URL|FI_TRACES_URL/,
    );
  });
});

describe("SendTracesSetup", () => {
  it("renders all 6 verified traceAI auto-tracer language tabs with real commands and NO Listen for traces button", () => {
    renderSetup();

    expect(AUTO_TRACER_LANGUAGES.map((l) => l.label)).toEqual([
      "Python",
      "Node.js",
      "Java",
      "Go",
      ".NET",
      "Ruby",
    ]);
    expect(screen.queryByText(/Listen for traces/i)).toBeNull();
    expect(screen.queryByRole("button", { name: /Listen/i })).toBeNull();

    const setup = screen.getByTestId("send-traces-setup");
    // Python (default)
    expect(setup).toHaveTextContent(
      'pip install -U "fi-instrumentation-otel>=1.5.0"',
    );
    expect(setup).toHaveTextContent("export FI_PROJECT_NAME='refund-bot'");
    expect(setup).toHaveTextContent("fi-instrument python app.py");
    expect(setup).not.toHaveTextContent("FI_BASE_URL");

    // Node.js
    fireEvent.click(screen.getByRole("button", { name: "Node.js" }));
    expect(setup).toHaveTextContent("npm install @traceai/auto");
    expect(setup).toHaveTextContent(
      'NODE_OPTIONS="--require @traceai/auto/register" npm start',
    );

    // Java
    fireEvent.click(screen.getByRole("button", { name: "Java" }));
    expect(setup).toHaveTextContent("traceai-javaagent-1.4.1.jar");
    expect(setup).toHaveTextContent("-javaagent:traceai-javaagent-1.4.1.jar");

    // Go
    fireEvent.click(screen.getByRole("button", { name: "Go" }));
    expect(setup).toHaveTextContent("github.com/future-agi/traceAI/go/auto");
    expect(setup).toHaveTextContent(
      'import _ "github.com/future-agi/traceAI/go/auto"',
    );

    // .NET
    fireEvent.click(screen.getByRole("button", { name: ".NET" }));
    expect(setup).toHaveTextContent("DOTNET_STARTUP_HOOKS");
    expect(setup).toHaveTextContent("TraceAI.AutoInstrumentation.dll");

    // Ruby
    fireEvent.click(screen.getByRole("button", { name: "Ruby" }));
    expect(setup).toHaveTextContent("gem 'traceai-auto'");
    expect(setup).toHaveTextContent("-rtraceai/auto");
  });

  it("shows a self-hosted install's API and collector in the keys step", () => {
    mockSdkUrls.value = {
      apiUrl: "https://fi.acme.test",
      tracesUrl: "https://otlp.acme.test",
    };
    renderSetup();

    const setup = screen.getByTestId("send-traces-setup");
    expect(setup).toHaveTextContent("export FI_BASE_URL='https://fi.acme.test'");
    expect(setup).toHaveTextContent(
      "export FI_TRACES_URL='https://otlp.acme.test'",
    );
  });

  it("copies a coding-agent prompt and toggles its preview", async () => {
    renderSetup();

    fireEvent.click(
      screen.getByRole("button", { name: "Copy prompt for your coding agent" }),
    );
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
        expect.stringContaining('set FI_PROJECT_NAME to "refund-bot"'),
      ),
    );
    expect(
      await screen.findByRole("button", { name: "Copied" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(screen.getByTestId("coding-agent-prompt-preview")).toHaveTextContent(
      "fi-instrument",
    );
  });

  it("folds register() / instrumentor steps under Set it up in code instead and lazy-fetches SDK snippets", async () => {
    renderSetup();
    expect(axios.get).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole("button", { name: /Set it up in code instead/i }),
    );
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        "/tracer/project/project_sdk_code/",
        { params: { project_type: "observe" } },
      ),
    );
    const manual = screen.getByTestId("setup-in-code-instead");
    await waitFor(() =>
      expect(manual).toHaveTextContent('register(project_name="FUTURE_AGI")'),
    );
  });

  it("shows honest simulation traces copy for both code and endpoint/phone agents", () => {
    const codeView = renderSetup({ agentKind: "source", source: "github" });
    expect(screen.getByTestId("simulation-traces-note")).toHaveTextContent(
      "Simulation runs aren't sent here; each keeps its own traces.",
    );
    codeView.unmount();

    renderSetup({
      agentKind: "endpoint",
      source: "phone",
      provider: "others",
      projectName: "clinic-line",
    });
    const note = screen.getByTestId("simulation-traces-note");
    expect(note).toHaveTextContent(
      "Our simulated calls reach its live deployment, so they show up in clinic-line too.",
    );
    expect(note).not.toHaveTextContent(/tagged as simulated/i);
  });

  it("hides Open a draft pull request when backend contract is absent and wires it when available", () => {
    const hiddenView = renderSetup();
    expect(
      screen.queryByRole("button", { name: /Open a draft pull request/i }),
    ).toBeNull();
    hiddenView.unmount();

    mockDraftPrAvailable.value = true;
    renderSetup();
    const prButton = screen.getByRole("button", {
      name: "Open a draft pull request",
    });
    expect(prButton).toBeEnabled();
    fireEvent.click(prButton);
    expect(mockDraftPrMutate).toHaveBeenCalledTimes(1);
  });

  it("never exposes Draft PR on an unsaved LinkTracingProjectPanel create preview even when agent already has a linked project", () => {
    mockDraftPrAvailable.value = true;
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <LinkTracingProjectPanel
          agent={{
            id: "a-1",
            name: "Refund bot",
            agentKind: "source",
            source: "github",
            observeProject: { id: "p-old", name: "old-proj" },
          }}
          mode="link"
          canEdit
          onModeChange={vi.fn()}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    fireEvent.click(
      screen.getByRole("radio", { name: /Create a new project/i }),
    );
    expect(screen.getByTestId("send-traces-setup")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Open a draft pull request/i }),
    ).toBeNull();
  });
});
