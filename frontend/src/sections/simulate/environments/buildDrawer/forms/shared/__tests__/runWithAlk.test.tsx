import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  within,
} from "src/utils/test-utils";
import RunWithAlk from "../RunWithAlk";
import {
  ALK_FRAMEWORKS_BUNDLES_DOCS_URL,
  ALK_LOCAL_DOCS_URL,
  ALK_TOGGLE_LABEL,
  DEFAULT_BUNDLE_PATH,
  DEFAULT_REPO_PATH,
  alkRepoPath,
  buildAlkInstallSnippet,
} from "../runWithAlk.constants";

const mockNavigate = vi.hoisted(() => vi.fn());
const mockHarnessApi = vi.hoisted(() => ({
  preflightHarnessJob: vi.fn(),
  storeHarnessSecretValues: vi.fn(),
  createHarnessJob: vi.fn(),
  harnessIdempotencyKey: () => "idem-test",
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
  uploadHarnessSource: vi.fn(),
}));

vi.mock("react-router-dom", async () => {
  const actual =
    await vi.importActual<typeof import("react-router-dom")>(
      "react-router-dom",
    );
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAuthContext: () => ({ role: "Member" }),
}));

vi.mock("src/api/integrations", () => ({
  useGitHubConnection: () => ({ data: null, isLoading: false, isError: false }),
  useSourceRepositories: () => ({ data: [], isFetching: false }),
  useSourceBranches: () => ({ data: [], isFetching: false }),
}));

vi.mock("src/api/agents/agentConnect", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useStartScan: () => ({ mutate: vi.fn(), isPending: false }),
  useAgentScan: () => ({ data: undefined, isError: false }),
  useConnectAgent: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/api/harness/harness", () => mockHarnessApi);

const { default: RepoForm } = await import("../../RepoForm");
const { default: UploadForm } = await import("../../UploadForm");
const { GitHubCodeForm, UploadCodeForm } = await import(
  "../../ConnectCodeForm"
);

const renderWithProviders = (ui: JSX.Element) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

beforeEach(() => {
  mockNavigate.mockReset();
  mockHarnessApi.preflightHarnessJob.mockReset();
  mockHarnessApi.storeHarnessSecretValues.mockReset();
  mockHarnessApi.createHarnessJob.mockReset();
  mockHarnessApi.uploadHarnessSource.mockReset();
});

describe("alkRepoPath and buildAlkInstallSnippet", () => {
  it("extracts the repo folder name or falls back to ./your-repo", () => {
    expect(alkRepoPath("acme/support-agent")).toBe("./support-agent");
    expect(alkRepoPath("acme/support-agent.git")).toBe("./support-agent");
    expect(alkRepoPath("")).toBe(DEFAULT_REPO_PATH);
    expect(alkRepoPath(null)).toBe(DEFAULT_REPO_PATH);
  });

  it("includes --telemetry offline and the resolved path", () => {
    const snippet = buildAlkInstallSnippet("./billing-bot");
    expect(snippet).toBe(
      [
        "pip install agent-learning-kit",
        "agent-learn doctor",
        "agent-learn harness auto --path ./billing-bot --count 10 --telemetry offline",
      ].join("\n"),
    );
  });
});

describe("RunWithAlk panel", () => {
  it("starts closed and toggles open and closed on click", () => {
    renderWithProviders(<RunWithAlk path="./support-agent" />);
    const toggle = screen.getByRole("button", { name: ALK_TOGGLE_LABEL });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByText("What leaves your machine"),
    ).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Install")).toBeInTheDocument();
    expect(screen.getByText("What leaves your machine")).toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByText("What leaves your machine"),
    ).not.toBeInTheDocument();
  });

  it("renders install snippet, 5 boundary rows, Needs, Cloud only, and both docs links without invalid commands", () => {
    const { container } = renderWithProviders(
      <RunWithAlk path="./support-agent" />,
    );
    fireEvent.click(screen.getByRole("button", { name: ALK_TOGGLE_LABEL }));

    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre?.textContent).toContain("pip install agent-learning-kit");
    expect(pre?.textContent).toContain("agent-learn doctor");
    expect(pre?.textContent).toContain(
      "agent-learn harness auto --path ./support-agent --count 10 --telemetry offline",
    );

    const table = screen.getByRole("table", {
      name: "What leaves your machine",
    });
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(5);
    expect(table.textContent).toContain("Model steps");
    expect(table.textContent).toContain("AGENTCC_API_KEY");
    expect(table.textContent).toContain("Your agent's own calls");
    expect(table.textContent).toContain("Future AGI");
    expect(table.textContent).toContain("--local-only");
    expect(table.textContent).toContain("Builds");
    expect(table.textContent).toContain("Anything else from ALK");
    expect(table.textContent).toContain("No analytics and no update check.");

    expect(screen.getByText("Needs")).toBeInTheDocument();
    expect(screen.getByText("3.10+")).toBeInTheDocument();
    expect(
      screen.getByText("Compose agents and container worlds"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Gemini via Agent Command Center or Vertex"),
    ).toBeInTheDocument();
    expect(screen.getByText("World container only")).toBeInTheDocument();

    expect(screen.getByText("Cloud only")).toBeInTheDocument();
    expect(screen.getByText("Epochs")).toBeInTheDocument();
    expect(screen.getByText("Insights")).toBeInTheDocument();
    expect(screen.getByText("Shared run history")).toBeInTheDocument();

    const networkLink = screen.getByRole("link", {
      name: "Network boundaries",
    });
    expect(networkLink).toHaveAttribute("href", ALK_LOCAL_DOCS_URL);
    expect(networkLink).toHaveAttribute("target", "_blank");
    expect(networkLink).toHaveAttribute("rel", "noopener noreferrer");

    const frameworksLink = screen.getByRole("link", {
      name: "Supported frameworks and bundle formats",
    });
    expect(frameworksLink).toHaveAttribute(
      "href",
      ALK_FRAMEWORKS_BUNDLES_DOCS_URL,
    );
    expect(frameworksLink).toHaveAttribute("target", "_blank");
    expect(frameworksLink).toHaveAttribute("rel", "noopener noreferrer");

    const fullText = container.textContent ?? "";
    expect(fullText).not.toContain("agent-learn connect");
    expect(fullText).not.toContain("UPDATE_CHECK");
  });
});

describe("Build drawer form mounts", () => {
  it("renders closed in RepoForm, updates path from repository input, and sends no requests when toggled", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const { container } = renderWithProviders(<RepoForm />);

    const toggle = screen.getByRole("button", { name: ALK_TOGGLE_LABEL });
    expect(toggle).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(toggle);
    expect(container.querySelector("pre")?.textContent).toContain(
      `--path ${DEFAULT_REPO_PATH} --count 10 --telemetry offline`,
    );

    fireEvent.change(screen.getByRole("textbox", { name: "Repository link" }), {
      target: { value: "https://github.com/acme/returns-agent" },
    });
    expect(container.querySelector("pre")?.textContent).toContain(
      "--path ./returns-agent --count 10 --telemetry offline",
    );

    expect(mockHarnessApi.preflightHarnessJob).not.toHaveBeenCalled();
    expect(mockHarnessApi.createHarnessJob).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it("renders closed in UploadForm with ./your-bundle and sends no requests when toggled", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const { container } = renderWithProviders(<UploadForm />);

    const toggle = screen.getByRole("button", { name: ALK_TOGGLE_LABEL });
    expect(toggle).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(toggle);
    expect(container.querySelector("pre")?.textContent).toContain(
      `--path ${DEFAULT_BUNDLE_PATH} --count 10 --telemetry offline`,
    );

    expect(mockHarnessApi.preflightHarnessJob).not.toHaveBeenCalled();
    expect(mockHarnessApi.uploadHarnessSource).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it("renders in the live drawer GitHubCodeForm and updates path when a repo link is pasted", () => {
    const { container } = renderWithProviders(
      <GitHubCodeForm item={{ id: "github" }} />,
    );
    const toggle = screen.getByRole("button", { name: ALK_TOGGLE_LABEL });
    expect(toggle).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(toggle);
    expect(container.querySelector("pre")?.textContent).toContain(
      `--path ${DEFAULT_REPO_PATH} --count 10 --telemetry offline`,
    );

    fireEvent.click(screen.getByText("Paste a repo link"));
    fireEvent.change(screen.getByRole("textbox", { name: "Repository link" }), {
      target: { value: "https://github.com/acme/orders-agent" },
    });
    expect(container.querySelector("pre")?.textContent).toContain(
      "--path ./orders-agent --count 10 --telemetry offline",
    );
  });

  it("renders in the live drawer UploadCodeForm with ./your-bundle", () => {
    const { container } = renderWithProviders(
      <UploadCodeForm item={{ id: "upload" }} />,
    );
    const toggle = screen.getByRole("button", { name: ALK_TOGGLE_LABEL });
    expect(toggle).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(toggle);
    expect(container.querySelector("pre")?.textContent).toContain(
      `--path ${DEFAULT_BUNDLE_PATH} --count 10 --telemetry offline`,
    );
  });
});
