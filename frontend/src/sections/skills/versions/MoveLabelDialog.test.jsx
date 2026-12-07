import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import MoveLabelDialog from "./MoveLabelDialog";

const mocks = vi.hoisted(() => ({
  labels: vi.fn(),
  compare: vi.fn(),
  move: vi.fn(),
  refetch: vi.fn(),
  toast: vi.fn(),
  evidence: vi.fn(),
  skillPatch: {},
}));
vi.mock("src/api/skills", () => ({
  useSkillLabels: mocks.labels,
  useSkillVersions: () => ({
    data: { results: [{ number: 3 }, { number: 2 }, { number: 1 }] },
  }),
  useSkill: () => ({
    data: { ...skill, ...mocks.skillPatch, labels: mocks.labels().data },
    refetch: async () => {
      const response = await mocks.refetch();
      return {
        ...response,
        data: response.data ? { ...skill, labels: response.data } : undefined,
      };
    },
  }),
  useSkillVersion: () => ({ data: { digest: "sha256:target" } }),
  useSkillCompare: mocks.compare,
  useSetSkillLabel: () => ({ mutateAsync: mocks.move, isPending: false }),
  getSkillErrorCode: (error) => error.code,
}));
vi.mock("src/api/skills/testing", () => ({
  useSkillTestEvidence: (...args) => mocks.evidence(...args),
  isActiveSkillJob: (status) =>
    ["queued", "running", "cancelling"].includes(status),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: mocks.toast }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/skills/components/VersionSelect", () => {
  function VersionSelect({ value, onChange }) {
    return (
      <select
        aria-label="Version"
        value={value}
        onChange={(event) => onChange(Number(event.target.value))}
      >
        {[1, 2, 3].map((number) => (
          <option key={number} value={number}>
            v{number}
          </option>
        ))}
      </select>
    );
  }
  VersionSelect.propTypes = {
    value: PropTypes.number,
    onChange: PropTypes.func,
  };
  return { default: VersionSelect };
});

const skill = {
  id: "skill-1",
  latestVersion: 3,
  releaseRevision: 4,
  protectedLabelNames: ["production"],
  permissions: { canManageLabelProtection: true, canRunTests: true },
};
const labelsResult = (version = 1) => ({
  data: [{ name: "production", version, canMove: true }],
  refetch: mocks.refetch,
});
const comparison = {
  summary: { added: 1, removed: 0, modified: 2, unchanged: 1 },
};

beforeEach(() => {
  vi.resetAllMocks();
  mocks.skillPatch = {};
  mocks.labels.mockReturnValue(labelsResult());
  mocks.compare.mockReturnValue({ data: comparison });
  mocks.move.mockResolvedValue({});
  mocks.refetch.mockResolvedValue(labelsResult(2));
  mocks.evidence.mockReturnValue({ data: { runs: [{ runId: "run-1" }] } });
});

describe("MoveLabelDialog", () => {
  it("shows the reviewed file summary and sends its current label version for CAS", async () => {
    const onClose = vi.fn();
    render(
      <MoveLabelDialog
        open
        onClose={onClose}
        skill={skill}
        label="production"
      />,
    );
    expect(screen.getByText("Currently points to v1.")).toBeInTheDocument();
    expect(screen.getByText("2 files modified")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    await waitFor(() =>
      expect(mocks.move).toHaveBeenCalledWith({
        label: "production",
        version: 3,
        expectedVersion: 1,
        expectedReleaseRevision: 4,
        expectedDigest: "sha256:target",
        evidenceRunId: null,
        note: "",
        requireNoteWithoutEvidence: true,
      }),
    );
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("does not silently adopt a background-refetched pointer", async () => {
    const { rerender } = render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    mocks.labels.mockReturnValue(labelsResult(2));
    rerender(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    await waitFor(() =>
      expect(mocks.move).toHaveBeenCalledWith(
        expect.objectContaining({ expectedVersion: 1 }),
      ),
    );
  });

  it("requires an explicit reload and review after a CAS conflict", async () => {
    mocks.move
      .mockRejectedValueOnce({ code: "label_conflict" })
      .mockResolvedValueOnce({});
    const onClose = vi.fn();
    render(
      <MoveLabelDialog
        open
        onClose={onClose}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    expect(
      await screen.findByText(/This label changed while you were reviewing it/),
    ).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    ).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Reload current label" }),
    );
    await screen.findByText("Currently points to v2.");
    expect(mocks.compare).toHaveBeenLastCalledWith(skill.id, 2, 3);
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    await waitFor(() =>
      expect(mocks.move).toHaveBeenLastCalledWith(
        expect.objectContaining({ expectedVersion: 2 }),
      ),
    );
  });

  it("explains a permission refusal instead of asking to try again", async () => {
    mocks.move.mockRejectedValueOnce({ statusCode: 403, code: "permission_denied", message: "Write access is required." });
    const onClose = vi.fn();
    render(
      <MoveLabelDialog
        open
        onClose={onClose}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    expect(
      await screen.findByText("You don't have permission to move labels on this skill. Ask a workspace admin for edit access."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Try again/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reload current label" })).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("keeps the reload path for a protected-label refusal", async () => {
    mocks.move.mockRejectedValueOnce({ statusCode: 403, code: "protected_label_forbidden" });
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    expect(
      await screen.findByText(/This label changed while you were reviewing it/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/You don't have permission/)).not.toBeInTheDocument();
  });

  it.each([
    ["access_revoked", { statusCode: 403, code: "access_revoked" }],
    ["principal_not_supported", { statusCode: 403, code: "principal_not_supported" }],
    ["a 403 with no code", { statusCode: 403 }],
  ])("keeps the existing message for another 403 (%s)", async (_, failure) => {
    mocks.move.mockRejectedValueOnce(failure);
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    expect(await screen.findByText("Could not move this label. Try again.")).toBeInTheDocument();
    expect(screen.queryByText(/You don't have permission/)).not.toBeInTheDocument();
  });

  it("keeps a conflict blocked when reloading fails", async () => {
    mocks.move.mockRejectedValueOnce({ code: "label_conflict" });
    mocks.refetch.mockRejectedValueOnce(new Error("Connection lost"));
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Reload current label" }),
    );
    expect(
      await screen.findByText(/Could not reload the current label/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    ).toBeDisabled();
  });

  it("uses must-not-exist CAS for new labels and rejects the virtual latest label", async () => {
    render(<MoveLabelDialog open onClose={vi.fn()} skill={skill} />);
    fireEvent.change(screen.getByLabelText("Label"), {
      target: { value: "latest" },
    });
    expect(
      screen.getByRole("button", { name: "Move latest from unassigned to v3" }),
    ).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Label"), {
      target: { value: "staging" },
    });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Move staging from unassigned to v3",
      }),
    );
    await waitFor(() =>
      expect(mocks.move).toHaveBeenCalledWith(
        expect.objectContaining({ label: "staging", expectedVersion: null }),
      ),
    );
  });

  it("enforces the label limit without blocking a move of an existing label", () => {
    mocks.labels.mockReturnValue({
      data: Array.from({ length: 20 }, (_, index) => ({
        name: `release-${index}`,
        version: 1,
        canMove: true,
      })),
    });
    render(<MoveLabelDialog open onClose={vi.fn()} skill={skill} />);
    expect(screen.getByText(/already has 20 labels/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    ).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Label"), {
      target: { value: "release-0" },
    });
    expect(
      screen.getByRole("button", { name: "Move release-0 from v1 to v3" }),
    ).toBeEnabled();
  });

  it("blocks promotion until the change summary is available", () => {
    mocks.compare.mockReturnValue({ isError: true, refetch: vi.fn() });
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    expect(
      screen.getByText("Could not compare these versions"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    ).toBeDisabled();
  });
});

// eslint-disable-next-line react/prop-types
vi.mock("src/sections/skills/tests/TestEvidence", () => ({
  default: ({ onSelectRun, variant }) => (
    <div data-testid="test-evidence" data-variant={variant}>
      Test evidence
      <button type="button" onClick={() => onSelectRun("run-1")}>
        Attach mocked evidence
      </button>
    </div>
  ),
}));
vi.mock("src/sections/skills/governance/LabelProtectionDialog", async () => {
  // A portal on top, like the real nested dialog, so the open outer dialog does not hide it.
  const { createPortal } = await import("react-dom");
  // eslint-disable-next-line react/prop-types
  return {
    default: ({ open }) =>
      open
        ? createPortal(
            <div role="dialog" aria-label="Manage label protection">
              <form onSubmit={(event) => event.preventDefault()}>
                Label rules<button type="submit">Save protection</button>
              </form>
            </div>,
            document.body,
          )
        : null,
  };
});

it("defaults to the newest different version and explains an explicit no-op", async () => {
  mocks.labels.mockReturnValue(labelsResult(3));
  render(
    <MoveLabelDialog open onClose={vi.fn()} skill={skill} label="production" />,
  );
  expect(screen.getByRole("combobox", { name: "Version" })).toHaveValue("2");
  fireEvent.change(screen.getByRole("combobox", { name: "Version" }), {
    target: { value: "3" },
  });
  expect(
    screen.getByText("Production already points to v3."),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Move production", exact: true }),
  ).toBeDisabled();
  expect(screen.getByText("Choose a different version")).toBeInTheDocument();
  expect(mocks.move).not.toHaveBeenCalled();
});

describe("moving production states its consequence at the point of decision", () => {
  const open = (label = "production") =>
    render(
      <MoveLabelDialog open onClose={vi.fn()} skill={skill} label={label} />,
    );
  it("says what happens to apps and pinned versions, and keeps the single click", async () => {
    open();
    expect(
      await screen.findByText(
        "Apps that follow production pick up v3 the next time they fetch. Pinned versions don't change.",
      ),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByRole("combobox", { name: "Version" }), {
      target: { value: "2" },
    });
    expect(
      screen.getByText(/pick up v2 the next time they fetch/),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /^Move production from v1 to v2$/ }),
    );
    await waitFor(() => expect(mocks.move).toHaveBeenCalledTimes(1));
  });
  it("shows the missing-evidence line once, as a warning beside the action, and requires a note when no runs exist", async () => {
    mocks.evidence.mockReturnValue({ data: { runs: [] } });
    open();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "No tests run for these files. Not tested is not a pass.",
    );
    expect(screen.getAllByText(/Not tested is not a pass/)).toHaveLength(1);
    expect(screen.queryByText("Test evidence")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Run tests" })).toHaveAttribute(
      "href",
      "/dashboard/skills/skill-1/edit?tab=tests",
    );
    const submit = screen.getByRole("button", {
      name: /^Move production from v1 to v3$/,
    });
    expect(submit).toBeDisabled();
    fireEvent.change(
      screen.getByRole("textbox", { name: /Why it goes out untested/i }),
      {
        target: { value: "Manual check approved" },
      },
    );
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    await waitFor(() => expect(mocks.move).toHaveBeenCalledTimes(1));
    expect(mocks.move.mock.calls[0][0]).toMatchObject({
      note: "Manual check approved",
    });
  });
  it("keeps Test evidence (and its attach control) when the version has runs", async () => {
    open();
    expect(await screen.findByText("Test evidence")).toBeInTheDocument();
    expect(
      screen.queryByText(/Not tested is not a pass/),
    ).not.toBeInTheDocument();
  });
  const sharedRun = {
    runId: "run-1",
    canAttach: true,
    visibility: "workspace",
    status: "completed",
    currentness: { content: true, payloadAvailable: true },
  };
  it("says beside the unchanged move action that attached evidence is saved with the move", async () => {
    mocks.evidence.mockReturnValue({ data: { runs: [sharedRun] } });
    open();
    await screen.findByText("Test evidence");
    expect(
      screen.queryByText(/saves the attached test evidence/),
    ).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Attach mocked evidence" }),
    );
    expect(
      screen.getByText(
        "Moving saves the attached test evidence with this label change.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /^Move production from v1 to v3$/ }),
    );
    await waitFor(() => expect(mocks.move).toHaveBeenCalledTimes(1));
    expect(mocks.move.mock.calls[0][0]).toMatchObject({
      evidenceRunId: "run-1",
      expectedVersion: 1,
    });
  });
  it("stops promising the attachment once it no longer matches the target, without silently dropping it", async () => {
    mocks.evidence.mockImplementation((_, candidate) => ({
      data: { runs: candidate?.version === 3 ? [sharedRun] : [] },
    }));
    open();
    await screen.findByText("Test evidence");
    fireEvent.click(
      screen.getByRole("button", { name: "Attach mocked evidence" }),
    );
    expect(
      screen.getByText(
        "Moving saves the attached test evidence with this label change.",
      ),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByRole("combobox", { name: "Version" }), {
      target: { value: "2" },
    });
    expect(
      screen.queryByText(/saves the attached test evidence/),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Test evidence")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /^Move production from v1 to v2$/ }),
    );
    await waitFor(() => expect(mocks.move).toHaveBeenCalledTimes(1));
    expect(mocks.move.mock.calls[0][0]).toMatchObject({
      evidenceRunId: "run-1",
      version: 2,
    });
  });
  it("does not talk about production for another label", async () => {
    mocks.labels.mockReturnValue({
      data: [
        { name: "staging", version: 1, canMove: true },
        { name: "production", version: 2, canMove: true },
      ],
      refetch: mocks.refetch,
    });
    open("staging");
    await screen.findByText("Currently points to v1.");
    expect(
      screen.queryByText(/Apps that follow production/),
    ).not.toBeInTheDocument();
  });
});

describe("UXF-11: the evidence is one summary line", () => {
  it("asks TestEvidence for its summary variant (details collapsed under Technical details)", async () => {
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    expect(await screen.findByTestId("test-evidence")).toHaveAttribute(
      "data-variant",
      "summary",
    );
  });
});

describe("UXF-09: the release rule at the point of action", () => {
  const PROTECTED_RULE =
    "Production is a protected label: only workspace or organization admins can move it, and automation can't.";
  // "protected" may appear only as the defined term "protected label(s)".
  const bareProtected = () =>
    document.body.textContent
      .replace(/protected labels?/gi, "")
      .match(/protected/i);

  it("states the protected-label rule beside the move, and an admin can open the rules", async () => {
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    expect(await screen.findByText(PROTECTED_RULE)).toBeInTheDocument();
    expect(bareProtected()).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Change rules" }));
    expect(
      screen.getByRole("dialog", { name: "Manage label protection" }),
    ).toBeInTheDocument();
  });

  it("opening the rules does not change what the move sends", async () => {
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Change rules" }),
    );
    // Saving or pressing Enter in the rules dialog never moves the label.
    const rules = screen.getByRole("dialog", {
      name: "Manage label protection",
    });
    fireEvent.keyDown(rules, { key: "Enter" });
    fireEvent.click(
      within(rules).getByRole("button", { name: "Save protection" }),
    );
    fireEvent.submit(rules.querySelector("form"));
    expect(mocks.move).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: /^Move production from v1 to v3$/ }),
    );
    await waitFor(() =>
      expect(mocks.move).toHaveBeenCalledWith({
        label: "production",
        version: 3,
        expectedVersion: 1,
        expectedReleaseRevision: 4,
        expectedDigest: "sha256:target",
        evidenceRunId: null,
        note: "",
        requireNoteWithoutEvidence: true,
      }),
    );
  });

  it("says an unprotected label is not protected, built from the same rules", async () => {
    mocks.labels.mockReturnValue({
      data: [
        { name: "staging", version: 1, canMove: true },
        { name: "production", version: 2, canMove: true },
      ],
      refetch: mocks.refetch,
    });
    render(
      <MoveLabelDialog open onClose={vi.fn()} skill={skill} label="staging" />,
    );
    expect(
      await screen.findByText(
        "Staging isn't a protected label: anyone who can edit can move it.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(PROTECTED_RULE)).not.toBeInTheDocument();
  });

  it("uses the skill's current rules from the server, not a fixed label name", async () => {
    mocks.skillPatch = { protectedLabelNames: ["release-gate"] };
    mocks.labels.mockReturnValue({
      data: [{ name: "release-gate", version: 1, canMove: true }],
      refetch: mocks.refetch,
    });
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="release-gate"
      />,
    );
    expect(
      await screen.findByText(
        "Release-gate is a protected label: only workspace or organization admins can move it, and automation can't.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/^Production is a protected label/),
    ).not.toBeInTheDocument();
  });

  it("explains a member's disabled move without a Change rules link", async () => {
    const member = {
      ...skill,
      permissions: { canManageLabelProtection: false, canRunTests: true },
    };
    mocks.skillPatch = { permissions: member.permissions };
    mocks.labels.mockReturnValue({
      data: [
        { name: "production", version: 1, canMove: false, isProtected: true },
      ],
      refetch: mocks.refetch,
    });
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={member}
        label="production"
      />,
    );
    expect(
      await screen.findByText(
        "Only workspace or organization admins can move Production. You can still publish new versions.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(PROTECTED_RULE)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Move production from v1 to v3$/ }),
    ).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "Change rules" }),
    ).not.toBeInTheDocument();
    expect(bareProtected()).toBeNull();
  });

  it("preserves CAS conflict alert when editing the note field", async () => {
    mocks.move.mockRejectedValueOnce({ code: "label_conflict" });
    render(
      <MoveLabelDialog
        open
        onClose={vi.fn()}
        skill={skill}
        label="production"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /Move production from .* to v3/ }),
    );
    expect(
      await screen.findByRole("button", { name: "Reload current label" }),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Note (optional)"), {
      target: { value: "still conflicted" },
    });
    expect(
      screen.getByRole("button", { name: "Reload current label" }),
    ).toBeInTheDocument();
  });
});
