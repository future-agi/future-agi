import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { renderWithRouter, screen } from "src/utils/test-utils";
import VersionsTab from "./VersionsTab";

// Runs the real useSkillsAccess (no access mock) so the role rule itself is
// what enables or disables Restore and Set label.
const mocks = vi.hoisted(() => ({
  versions: vi.fn(),
  labels: vi.fn(),
  push: vi.fn(),
  org: {},
  workspace: {},
}));
vi.mock("src/api/skills/testing", () => ({
  useSkillV11Scope: () => ({ scope: { organizationId: "org", workspaceId: "ws" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({ useOrganization: () => mocks.org }));
vi.mock("src/contexts/WorkspaceContext", () => ({ useWorkspace: () => mocks.workspace }));
vi.mock("src/api/skills", () => ({
  useSkillVersions: mocks.versions,
  useSkillLabels: mocks.labels,
}));
vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: mocks.push }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("./MoveLabelDialog", () => ({ default: vi.fn(() => null) }));
vi.mock("./LabelHistoryDrawer", () => ({ default: vi.fn(() => null) }));
vi.mock("./RestoreVersionDialog", () => ({ default: vi.fn(() => null) }));
vi.mock("src/sections/skills/governance/LabelProtectionDialog", () => ({ default: vi.fn(() => null) }));

const skill = { id: "skill-1", name: "release-review", latestVersion: 3 };
const row = (number) => ({
  id: `version-${number}`,
  number,
  note: `Release ${number}`,
  createdAt: "2026-11-01T12:00:00Z",
  createdBy: { name: "Test author" },
  labels: [],
  digest: `sha256:${"a".repeat(64)}`,
  fileCount: 2,
});
const roleAt = (orgLevel, wsLevel, currentWorkspaceRole) => {
  mocks.org = { isReady: true, currentOrganizationId: "org", orgLevel };
  mocks.workspace = { isReady: true, currentWorkspaceId: "ws", wsLevel, currentWorkspaceRole };
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.versions.mockReturnValue({ data: { results: [row(3), row(2), row(1)], count: 3 }, refetch: vi.fn(), isLoading: false });
  mocks.labels.mockReturnValue({ data: [{ name: "production", version: 2 }] });
});

describe("VersionsTab with the real Skills role rule", () => {
  it("disables Restore and Set label with the viewer reason for an organization Member who is a workspace Viewer", async () => {
    const user = userEvent.setup();
    // user-info reports wsLevel 3 (the higher of org Member and workspace Viewer); the server refuses this user's writes.
    roleAt(3, 3, "workspace_viewer");
    renderWithRouter(<VersionsTab skill={skill} />);
    expect(screen.getByRole("button", { name: "Set label" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Actions for v3" }));
    const restore = screen.getByRole("menuitem", { name: /^Restore as new version/ });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveTextContent("Viewers can't restore versions. Ask a workspace admin for edit access.");
    const label = screen.getByRole("menuitem", { name: /^Set label…/ });
    expect(label).toHaveAttribute("aria-disabled", "true");
    expect(label).toHaveTextContent("Viewers can't set labels. Ask a workspace admin for edit access.");
  });

  it("disables a label's Move for an organization Member who is a workspace Viewer, even when the server allows it", async () => {
    const user = userEvent.setup();
    roleAt(3, 3, "workspace_viewer");
    mocks.labels.mockReturnValue({ data: [{ name: "staging", version: 2, canMove: true }] });
    renderWithRouter(<VersionsTab skill={skill} />);
    await user.click(screen.getByRole("button", { name: "Actions for staging" }));
    const move = screen.getByRole("menuitem", { name: /^Move/ });
    expect(move).toHaveAttribute("aria-disabled", "true");
    expect(move).toHaveTextContent("Viewers can't set labels. Ask a workspace admin for edit access.");
  });

  it("keeps a label's Move enabled for a workspace Member when the server allows it", async () => {
    const user = userEvent.setup();
    roleAt(3, 3, "workspace_member");
    mocks.labels.mockReturnValue({ data: [{ name: "staging", version: 2, canMove: true }] });
    renderWithRouter(<VersionsTab skill={skill} />);
    await user.click(screen.getByRole("button", { name: "Actions for staging" }));
    expect(screen.getByRole("menuitem", { name: "Move" })).not.toHaveAttribute("aria-disabled");
  });

  it("keeps Restore and Set label enabled for an organization Member who is a workspace Member", async () => {
    const user = userEvent.setup();
    roleAt(3, 3, "workspace_member");
    renderWithRouter(<VersionsTab skill={skill} />);
    expect(screen.getByRole("button", { name: "Set label" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Actions for v3" }));
    expect(screen.getByRole("menuitem", { name: "Restore as new version" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("menuitem", { name: "Set label…" })).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByText(/Viewers can't/)).not.toBeInTheDocument();
  });
});
