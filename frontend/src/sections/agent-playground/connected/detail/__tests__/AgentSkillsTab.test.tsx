import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ROLES } from "src/utils/rolePermissionMapping";
import {
  buildGithubImportSource,
  extractRepoSkillFolders,
  isLibrarySkillsSupported,
  matchRuntimeSkillObserved,
} from "../agentSkillsUtils";
import AgentSkillsTab from "../AgentSkillsTab";

const mocks = vi.hoisted(() => ({
  role: "Owner",
  route: vi.fn(),
  pinned: vi.fn(),
  version: vi.fn(),
  changeMutate: vi.fn(),
  codeTree: vi.fn(),
  runtimeAgent: vi.fn(),
  skillsList: vi.fn(),
  skillLabels: vi.fn(),
  skillVersions: vi.fn(),
  snackbar: vi.fn(),
  importProps: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args: unknown[]) => mocks.snackbar(...args),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: (...args: unknown[]) => mocks.version(...args),
  useChangeVersion: () => ({
    mutateAsync: mocks.changeMutate,
    isPending: false,
  }),
  useCodeTree: (...args: unknown[]) => mocks.codeTree(...args),
}));

vi.mock("src/api/skills/runtime", () => ({
  useProjectRuntimeSkills: (...args: unknown[]) => mocks.runtimeAgent(...args),
}));

vi.mock("src/api/skills", () => ({
  useSkillsList: (...args: unknown[]) => mocks.skillsList(...args),
  useSkillLabels: (...args: unknown[]) => mocks.skillLabels(...args),
  useSkillVersions: (...args: unknown[]) => mocks.skillVersions(...args),
}));

vi.mock("../useAgentRoute", () => ({
  default: () => mocks.route(),
}));

vi.mock("../usePinnedVersions", () => ({
  default: () => mocks.pinned(),
}));

vi.mock("../AgentTracingProjectNote", () => ({
  default: ({
    agent,
    canEdit,
  }: {
    agent: { name: string };
    canEdit?: boolean;
  }) => (
    <div
      data-testid="tracing-project-note"
      data-can-edit={String(Boolean(canEdit))}
    >
      Link tracing for {agent.name}
    </div>
  ),
}));

vi.mock("src/sections/skills/library/ImportSkillsDialog", () => ({
  default: (props: Record<string, unknown>) => {
    mocks.importProps(props);
    return props.open ? (
      <div data-testid="import-skills-dialog">
        {String((props.initialGithubSource as { url?: string })?.url || "")}|
        {String((props.initialGithubSource as { path?: string })?.path || "")}
      </div>
    ) : null;
  },
}));

vi.mock("src/sections/skills/components/VersionSelect", () => ({
  default: ({
    value,
    onChange,
  }: {
    value: number | string;
    onChange: (v: number) => void;
  }) => (
    <select
      aria-label="Version"
      value={value}
      onChange={(e) => onChange(Number(e.target.value))}
    >
      <option value={1}>v1</option>
    </select>
  ),
}));

function renderTab() {
  return render(
    <MemoryRouter>
      <AgentSkillsTab />
    </MemoryRouter>,
  );
}

describe("agentSkillsUtils", () => {
  it("supports only github and archive code agents", () => {
    expect(
      isLibrarySkillsSupported({ source: "github", agentKind: "source" }),
    ).toBe(true);
    expect(
      isLibrarySkillsSupported({ source: "archive", agentKind: "source" }),
    ).toBe(true);
    expect(isLibrarySkillsSupported({ source: "vapi", provider: "vapi" })).toBe(
      false,
    );
    expect(
      isLibrarySkillsSupported({ source: "retell", provider: "retell" }),
    ).toBe(false);
    expect(
      isLibrarySkillsSupported({ source: "livekit", provider: "livekit" }),
    ).toBe(false);
    expect(
      isLibrarySkillsSupported({ source: "phone", provider: "phone" }),
    ).toBe(false);
    expect(
      isLibrarySkillsSupported({ source: "remote", provider: "remote" }),
    ).toBe(false);
    expect(isLibrarySkillsSupported({ source: "mcp", provider: "mcp" })).toBe(
      false,
    );
  });

  it("extracts folders holding SKILL.md and builds GitHub import seed", () => {
    const folders = extractRepoSkillFolders([
      { path: "README.md" },
      { path: "skills/refund/SKILL.md" },
      { path: "skills/refund/notes.md" },
      { path: "SKILL.md" },
    ]);
    expect(folders.map((f) => [f.name, f.folder, f.skillMdPath])).toEqual([
      ["Repository root", "", "SKILL.md"],
      ["refund", "skills/refund", "skills/refund/SKILL.md"],
    ]);
    expect(
      buildGithubImportSource(
        {
          kind: "github",
          repository: "acme/agent",
          ref: "main",
          subpath: "apps/bot",
        },
        "skills/refund",
      ),
    ).toEqual({
      url: "https://github.com/acme/agent",
      path: "apps/bot/skills/refund",
      ref: "main",
    });
  });

  it("matches runtime observed skill rows", () => {
    expect(
      matchRuntimeSkillObserved(
        { skillId: "s-1", skillName: "refund-policy" },
        [{ skillId: "s-1", version: 2, loads: 5 }],
      ),
    ).toEqual({ observed: true, loadedVersion: 2, loadCount: 5 });
    expect(
      matchRuntimeSkillObserved({ skillId: "s-2", skillName: "other" }, [
        { skillId: "s-1", version: 2, loads: 5 },
      ]),
    ).toEqual({ observed: false, loadedVersion: null, loadCount: null });
  });
});

describe("AgentSkillsTab", () => {
  const selectVersion = vi.fn();

  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    mocks.role = ROLES.OWNER;
    mocks.pinned.mockReturnValue({ versions: [{ id: "ver-1", number: 1 }] });
    mocks.route.mockReturnValue({
      agentId: "agent-1",
      agent: {
        id: "agent-1",
        name: "support-agent",
        agentKind: "source",
        source: "github",
        activeVersionId: "ver-1",
        observeProject: null,
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: "ver-1",
      selectVersion,
    });
    mocks.version.mockReturnValue({
      isPending: false,
      isError: false,
      data: {
        id: "ver-1",
        number: 1,
        source: { kind: "github", repository: "acme/support", ref: "main" },
        librarySkills: [
          {
            id: "bind-1",
            skillId: "skill-1",
            skillName: "refund-policy",
            skillDescription: "Handle refund approvals.",
            selector: { label: "production" },
            selectorKind: "label",
            label: "production",
            resolvedVersionId: "sv-1",
            resolvedVersionNumber: 1,
            display: "Follows production · v1",
            attachedAt: "2026-12-04T00:00:00Z",
          },
        ],
      },
    });
    mocks.codeTree.mockReturnValue({
      isLoading: false,
      isError: false,
      data: {
        files: [{ path: "skills/triage/SKILL.md" }],
      },
    });
    mocks.runtimeAgent.mockReturnValue({
      isPending: false,
      data: { rows: [] },
    });
    mocks.skillsList.mockReturnValue({
      isPending: false,
      isError: false,
      data: {
        results: [
          {
            id: "skill-2",
            name: "tone-guide",
            description: "Keep replies concise.",
            latestVersion: 1,
          },
        ],
      },
    });
    mocks.skillLabels.mockReturnValue({
      isPending: false,
      data: [{ name: "production", version: 1 }],
    });
    mocks.skillVersions.mockReturnValue({
      isPending: false,
      data: { results: [{ id: "sv-2", number: 1 }] },
    });
    mocks.changeMutate.mockResolvedValue({
      created: true,
      version: { id: "ver-2", version_number: 2, is_active: true },
    });
  });

  it("shows attached library skills, Activation · Observed honesty copy, unlinked tracing step, and repo skills", () => {
    renderTab();
    expect(screen.getByText("refund-policy")).toBeInTheDocument();
    expect(screen.getByText("Follows production · v1")).toBeInTheDocument();
    expect(screen.getByText("Activation · Observed")).toBeInTheDocument();
    expect(screen.getByTestId("tracing-project-note")).toHaveTextContent(
      "Link tracing for support-agent",
    );
    expect(screen.getByText("skills/triage/SKILL.md")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Add to library" }));
    expect(screen.getByTestId("import-skills-dialog")).toHaveTextContent(
      "https://github.com/acme/support|skills/triage",
    );
  });

  it("shows Observed status when tracing project returns matching runtime loads", () => {
    mocks.route.mockReturnValue({
      agentId: "agent-1",
      agent: {
        id: "agent-1",
        name: "support-agent",
        agentKind: "source",
        source: "github",
        activeVersionId: "ver-1",
        observeProject: { id: "proj-1", name: "Support Prod" },
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: "ver-1",
      selectVersion,
    });
    mocks.runtimeAgent.mockReturnValue({
      isPending: false,
      data: {
        rows: [
          {
            skillId: "skill-1",
            skillName: "refund-policy",
            version: 1,
            loads: 4,
          },
        ],
      },
    });
    renderTab();
    expect(screen.getByText("Observed · v1")).toBeInTheDocument();
    expect(screen.getByText("Support Prod")).toBeInTheDocument();
    expect(mocks.runtimeAgent).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "proj-1",
        skillIds: ["skill-1"],
        window: "7d",
        enabled: true,
      }),
    );
    const runtimeCall = mocks.runtimeAgent.mock.calls.at(-1)?.[0] as Record<
      string,
      unknown
    >;
    expect(runtimeCall).not.toHaveProperty("service");
    expect(runtimeCall).not.toHaveProperty("agent");
  });

  it("prefers activeVersionId when no version query param is set and hides edits on older or environment-managed versions", () => {
    mocks.route.mockReturnValue({
      agentId: "agent-1",
      agent: {
        id: "agent-1",
        name: "support-agent",
        agentKind: "source",
        source: "github",
        activeVersionId: "ver-active",
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: null,
      selectVersion,
    });
    mocks.pinned.mockReturnValue({
      versions: [
        { id: "ver-draft", number: 3 },
        { id: "ver-active", number: 2 },
      ],
    });
    renderTab();
    expect(mocks.version).toHaveBeenCalledWith("agent-1", "ver-active");

    cleanup();
    mocks.route.mockReturnValue({
      agentId: "agent-1",
      agent: {
        id: "agent-1",
        name: "support-agent",
        agentKind: "source",
        source: "github",
        activeVersionId: "ver-2",
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: "ver-1",
      selectVersion,
    });
    renderTab();
    expect(
      screen.getByText(/Switch to the current version to attach or detach/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Attach skill" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Detach" }),
    ).not.toBeInTheDocument();

    cleanup();
    mocks.route.mockReturnValue({
      agentId: "agent-1",
      agent: {
        id: "agent-1",
        name: "support-agent",
        agentKind: "source",
        source: "github",
        activeVersionId: "ver-1",
        managedByEnvironment: true,
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: "ver-1",
      selectVersion,
    });
    renderTab();
    expect(
      screen.getByText(/An environment manages this agent/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Attach skill" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Detach" }),
    ).not.toBeInTheDocument();
  });

  it("allows tracing project linking on environment-managed agents when role can update", () => {
    mocks.route.mockReturnValue({
      agentId: "agent-1",
      agent: {
        id: "agent-1",
        name: "support-agent",
        agentKind: "source",
        source: "github",
        activeVersionId: "ver-1",
        managedByEnvironment: true,
        observeProject: null,
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: "ver-1",
      selectVersion,
    });
    renderTab();
    expect(
      screen.getByText(/An environment manages this agent/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Attach skill" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Detach" }),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("tracing-project-note")).toHaveAttribute(
      "data-can-edit",
      "true",
    );

    cleanup();
    mocks.role = ROLES.VIEWER;
    renderTab();
    expect(screen.getByTestId("tracing-project-note")).toHaveAttribute(
      "data-can-edit",
      "false",
    );
  });

  it("renders Unsupported state for hosted agents", () => {
    mocks.route.mockReturnValue({
      agentId: "agent-vapi",
      agent: {
        id: "agent-vapi",
        name: "voice-bot",
        agentKind: "provider",
        source: "vapi",
        provider: "vapi",
      },
      query: { isPending: false, isError: false, refetch: vi.fn() },
      versionId: "ver-vapi",
      selectVersion,
    });
    mocks.version.mockReturnValue({
      isPending: false,
      isError: false,
      data: {
        id: "ver-vapi",
        number: 1,
        source: { kind: "provider" },
        librarySkills: [],
      },
    });
    renderTab();
    expect(screen.getByText("Unsupported for this agent")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Attach skill" }),
    ).not.toBeInTheDocument();
  });

  it("attaches and detaches skills through versions/change kind=skills", async () => {
    renderTab();
    fireEvent.click(screen.getByRole("button", { name: "Attach skill" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("heading", { name: /^Attach skill/ }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("Attach skill", { selector: "h2" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Attach library skill")).not.toBeInTheDocument();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Attach skill" }),
    );
    await waitFor(() =>
      expect(mocks.changeMutate).toHaveBeenCalledWith({
        kind: "skills",
        attach: [{ skill_id: "skill-2", selector: { label: "production" } }],
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Detach" }));
    expect(
      await screen.findByText("Detach refund-policy?"),
    ).toBeInTheDocument();
    const confirmButtons = screen.getAllByRole("button", { name: "Detach" });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    await waitFor(() =>
      expect(mocks.changeMutate).toHaveBeenCalledWith({
        kind: "skills",
        detach: ["skill-1"],
      }),
    );
  });
});
