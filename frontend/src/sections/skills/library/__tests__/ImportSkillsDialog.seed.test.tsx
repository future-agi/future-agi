import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import ImportSkillsDialog from "../ImportSkillsDialog";

const api = vi.hoisted(() => ({
  preview: vi.fn(),
  importSkills: vi.fn(),
  limits: vi.fn(),
}));

vi.mock("src/api/skills", () => ({
  useImportPreview: () => ({ mutateAsync: api.preview, isPending: false }),
  useImportSkills: () => ({ mutateAsync: api.importSkills, isPending: false }),
  useSkill: () => ({ data: null, isError: false, refetch: vi.fn() }),
  useSkillsLimits: () => api.limits(),
}));

vi.mock("src/api/skills/testing", () => ({
  useSkillV11Scope: () => ({ identity: "org:ws:user" }),
}));

vi.mock("src/sections/skills/sources/GitHubImportPanel", () => ({
  default: () => <div>GitHub panel</div>,
}));

vi.mock("../RetainedMigrationPanel", () => ({
  default: () => <div>Migration panel</div>,
}));

const makeSeedFile = (content: string, relativePath: string): File => {
  const name = relativePath.split("/").pop() || "SKILL.md";
  const file = new File([content], name, { type: "text/plain" });
  Object.defineProperty(file, "path", {
    value: relativePath,
    configurable: true,
  });
  return file;
};

const bundle = (name = "refund-policy") => ({
  key: `bundle:${name}`,
  name,
  root: name,
  fileCount: 2,
  totalBytes: 256,
  status: "new",
  skillId: null,
  checks: { summary: { errors: 0, warnings: 0, infos: 0 }, items: [] },
});

describe("ImportSkillsDialog initialUploadSeed (TH-16850)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.limits.mockReturnValue({ data: {} });
  });

  it("auto-previews pre-seeded archive files and imports them directly", async () => {
    const files = [
      makeSeedFile(
        "---\nname: refund-policy\ndescription: Handle refunds carefully.\n---\n# Refund",
        "refund-policy/SKILL.md",
      ),
      makeSeedFile("Extra guidelines", "refund-policy/notes.md"),
    ];
    api.preview.mockResolvedValueOnce({
      bundles: [bundle("refund-policy")],
      rejected: [],
      skipped: [],
    });
    api.importSkills.mockResolvedValueOnce({
      created: [{ key: "bundle:refund-policy", name: "refund-policy" }],
      updated: [],
      unchanged: [],
      failed: [],
    });

    renderWithRouter(
      <ImportSkillsDialog
        open
        onClose={vi.fn()}
        initialTab="upload"
        initialUploadSeed={{
          sourceLabel: "skills/refund-policy",
          files,
          skipped: [
            {
              path: "skills/refund-policy/diagram.png",
              reason: "Binary files can't be imported as skills.",
            },
          ],
          isLoading: false,
          error: null,
        }}
      />,
    );

    expect(
      screen.getByText("Loaded 2 files from skills/refund-policy."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "skills/refund-policy/diagram.png: Binary files can't be imported as skills.",
      ),
    ).toBeInTheDocument();

    await waitFor(() => expect(api.preview).toHaveBeenCalledTimes(1));
    const previewForm = api.preview.mock.calls[0][0] as FormData;
    expect(previewForm).toBeInstanceOf(FormData);
    expect(
      previewForm
        .getAll("files")
        .map((entry) => (entry as File).name),
    ).toEqual(["refund-policy/SKILL.md", "refund-policy/notes.md"]);

    expect(
      await screen.findByRole("checkbox", { name: "Select refund-policy" }),
    ).toBeChecked();

    const importBtn = screen.getByRole("button", { name: /^Import$/ });
    expect(importBtn).toBeEnabled();
    fireEvent.click(importBtn);

    await waitFor(() => expect(api.importSkills).toHaveBeenCalledTimes(1));
    expect(
      await screen.findByText(/1 created · 0 updated · 0 up to date · 0 failed/),
    ).toBeInTheDocument();
  });

  it("shows a loading skeleton while archive files are being fetched", () => {
    renderWithRouter(
      <ImportSkillsDialog
        open
        onClose={vi.fn()}
        initialTab="upload"
        initialUploadSeed={{
          sourceLabel: "skills/refund-policy",
          files: [],
          skipped: [],
          isLoading: true,
          error: null,
        }}
      />,
    );

    expect(
      screen.getByLabelText("Loading skill files from uploaded archive"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview import" }),
    ).toBeDisabled();
    expect(api.preview).not.toHaveBeenCalled();
  });

  it("shows a retryable error when loading archive files fails and still allows manual upload", () => {
    const onRetry = vi.fn();
    renderWithRouter(
      <ImportSkillsDialog
        open
        onClose={vi.fn()}
        initialTab="upload"
        initialUploadSeed={{
          sourceLabel: "skills/refund-policy",
          files: [],
          skipped: [],
          isLoading: false,
          error:
            "Couldn't load this skill's files from the uploaded agent archive.",
          onRetry,
        }}
      />,
    );

    expect(
      screen.getByText(
        "Couldn't load this skill's files from the uploaded agent archive.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);

    // User can still override with manually chosen files.
    const folderInput = screen.getByLabelText("Choose skill folder");
    const manualFile = makeSeedFile("# Manual", "manual/SKILL.md");
    fireEvent.change(folderInput, { target: { files: [manualFile] } });
    expect(screen.getByText("1 file selected")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview import" }),
    ).toBeEnabled();
  });

  it("keeps seeded files available for manual retry if auto-preview fails", async () => {
    const files = [makeSeedFile("# Refund", "refund-policy/SKILL.md")];
    api.preview
      .mockRejectedValueOnce(new Error("temporary"))
      .mockResolvedValueOnce({
        bundles: [bundle("refund-policy")],
        rejected: [],
        skipped: [],
      });

    renderWithRouter(
      <ImportSkillsDialog
        open
        onClose={vi.fn()}
        initialTab="upload"
        initialUploadSeed={{
          sourceLabel: "skills/refund-policy",
          files,
          skipped: [],
          isLoading: false,
          error: null,
        }}
      />,
    );

    expect(
      await screen.findByText(/Couldn't preview these files/),
    ).toBeInTheDocument();
    const previewBtn = screen.getByRole("button", { name: "Preview import" });
    expect(previewBtn).toBeEnabled();
    fireEvent.click(previewBtn);

    expect(
      await screen.findByRole("checkbox", { name: "Select refund-policy" }),
    ).toBeChecked();
  });
});
