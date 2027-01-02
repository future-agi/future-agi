import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import type { NamedSuite } from "src/api/simulate-environments/namedSuites";
import TagsAndSuitesDrawer from "../TagsAndSuitesDrawer";
import { TAGS_AND_SUITES_TAB, type ManagedTag } from "../tagsAndSuitesUtils";

const SUITES: NamedSuite[] = [
  {
    id: "suite-1",
    name: "Refund release gate",
    description: "Must pass before deploy",
    version: 3,
    scenario_keys: ["scn-refund-dup", "scn-cancel-late"],
    revs: {
      "scn-refund-dup": {
        revision: 2,
        digest: "sha256:aaa",
        suite_version_id: "sv-2",
        behind_latest: false,
      },
      "scn-cancel-late": {
        revision: 1,
        digest: "sha256:bbb",
        suite_version_id: "sv-1",
        behind_latest: true,
      },
    },
    updated_at: "2026-12-03T10:00:00Z",
  },
];

const TAGS: ManagedTag[] = [
  { id: "risk=refund", name: "risk=refund", count: 4 },
  { id: "source=production", name: "source=production", count: 2 },
];

describe("TagsAndSuitesDrawer", () => {
  it("renders centered ClosableDialog with active tab title, section labels, and helper copy below lists", async () => {
    const user = userEvent.setup();

    render(
      <TagsAndSuitesDrawer
        open
        onClose={vi.fn()}
        suites={SUITES}
        tags={TAGS}
        onCreateSuite={vi.fn()}
        onRenameSuite={vi.fn()}
        onDeleteSuite={vi.fn()}
        onPinLatestSuite={vi.fn()}
        onShowSuite={vi.fn()}
        onDeleteTag={vi.fn()}
      />,
    );

    expect(screen.getByRole("dialog", { name: "Suites" })).toBeInTheDocument();
    expect(
      screen.getByText("Suites — select scenarios for a run"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/A suite is an exact set of scenarios/),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Suites (1)" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    await user.click(screen.getByRole("tab", { name: "Tags (2)" }));
    expect(screen.getByRole("dialog", { name: "Tags" })).toBeInTheDocument();
    expect(screen.getByText("Tags — describe and filter")).toBeInTheDocument();
    expect(
      screen.getByText(/they never decide what runs/i),
    ).toBeInTheDocument();
  });

  it("keeps create suite form collapsed until + New suite is clicked, then creates and renames suites", async () => {
    const user = userEvent.setup();
    const onCreateSuite = vi.fn();
    const onRenameSuite = vi.fn();

    render(
      <TagsAndSuitesDrawer
        open
        onClose={vi.fn()}
        suites={SUITES}
        tags={TAGS}
        onCreateSuite={onCreateSuite}
        onRenameSuite={onRenameSuite}
        onDeleteSuite={vi.fn()}
        onPinLatestSuite={vi.fn()}
        onShowSuite={vi.fn()}
      />,
    );

    expect(
      screen.queryByPlaceholderText("New suite name"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "New suite" }));
    fireEvent.change(screen.getByPlaceholderText("New suite name"), {
      target: { value: "  Smoke suite  " },
    });
    await user.click(screen.getByRole("button", { name: "Create suite" }));
    expect(onCreateSuite).toHaveBeenCalledWith({
      name: "Smoke suite",
      description: "",
    });
    expect(
      screen.queryByPlaceholderText("New suite name"),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Rename Refund release gate" }),
    );
    const renameInput = screen.getByLabelText("Suite name");
    fireEvent.change(renameInput, { target: { value: "Refund gate v4" } });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onRenameSuite).toHaveBeenCalledWith("suite-1", "Refund gate v4");
  });

  it("inspects member revisions, pins latest, shows suite, and confirms delete", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const onDeleteSuite = vi.fn();
    const onPinLatestSuite = vi.fn();
    const onShowSuite = vi.fn();

    render(
      <TagsAndSuitesDrawer
        open
        onClose={onClose}
        suites={SUITES}
        tags={TAGS}
        onDeleteSuite={onDeleteSuite}
        onPinLatestSuite={onPinLatestSuite}
        onShowSuite={onShowSuite}
      />,
    );

    expect(screen.getByText("v3")).toBeInTheDocument();
    expect(screen.getByText("2 scenarios")).toBeInTheDocument();
    expect(screen.getByText("1 behind latest")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Pin latest" }));
    expect(onPinLatestSuite).toHaveBeenCalledWith("suite-1", [
      "scn-cancel-late",
    ]);

    await user.click(
      screen.getByRole("button", {
        name: "Toggle members for Refund release gate",
      }),
    );
    expect(screen.getByText("Must pass before deploy")).toBeInTheDocument();
    expect(screen.getByText("scn-refund-dup")).toBeInTheDocument();
    expect(screen.getByText("v2")).toBeInTheDocument();
    expect(screen.getByText("scn-cancel-late")).toBeInTheDocument();
    expect(screen.getByText("Behind latest")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show" }));
    expect(onShowSuite).toHaveBeenCalledWith("suite-1");
    expect(onClose).toHaveBeenCalledTimes(1);

    await user.click(
      screen.getByRole("button", { name: "Delete suite Refund release gate" }),
    );
    const confirmDialog = screen.getByRole("dialog", {
      name: "Delete suite Refund release gate?",
    });
    await user.click(
      within(confirmDialog).getByRole("button", { name: "Delete" }),
    );
    expect(onDeleteSuite).toHaveBeenCalledWith("suite-1");
  });

  it("lists tags with counts and confirms tag deletion", async () => {
    const user = userEvent.setup();
    const onDeleteTag = vi.fn();

    render(
      <TagsAndSuitesDrawer
        open
        defaultTab={TAGS_AND_SUITES_TAB.TAGS}
        onClose={vi.fn()}
        suites={SUITES}
        tags={TAGS}
        onDeleteTag={onDeleteTag}
      />,
    );

    expect(screen.getByText("risk=refund")).toBeInTheDocument();
    expect(screen.getByText("4")).toBeInTheDocument();
    expect(screen.getByText("source=production")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Delete tag risk=refund" }),
    );
    const confirmDialog = screen.getByRole("dialog", {
      name: "Delete tag risk=refund?",
    });
    await user.click(
      within(confirmDialog).getByRole("button", { name: "Delete" }),
    );
    expect(onDeleteTag).toHaveBeenCalledWith("risk=refund");
  });

  it("renders empty states and enforces readOnly mode in both tabs", async () => {
    const user = userEvent.setup();

    render(
      <TagsAndSuitesDrawer
        open
        readOnly
        onClose={vi.fn()}
        suites={[]}
        tags={[]}
        onCreateSuite={vi.fn()}
        onRenameSuite={vi.fn()}
        onDeleteSuite={vi.fn()}
        onPinLatestSuite={vi.fn()}
        onShowSuite={vi.fn()}
        onDeleteTag={vi.fn()}
      />,
    );

    expect(screen.getByText(/No suites yet/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "New suite" }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Tags (0)" }));
    expect(screen.getByText(/No tags yet/)).toBeInTheDocument();
  });

  it("shows server conflict error inline on New suite name, keeps input intact, and clears on edit or retry", async () => {
    const user = userEvent.setup();
    const conflictMessage =
      "A suite named 'Smoke' already exists in this environment";
    const onCreateSuite = vi
      .fn()
      .mockResolvedValueOnce(conflictMessage)
      .mockResolvedValueOnce(true);

    render(
      <TagsAndSuitesDrawer
        open
        onClose={vi.fn()}
        suites={SUITES}
        tags={TAGS}
        onCreateSuite={onCreateSuite}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New suite" }));
    const input = screen.getByPlaceholderText("New suite name");
    fireEvent.change(input, { target: { value: "Smoke" } });
    await user.click(screen.getByRole("button", { name: "Create suite" }));

    expect(await screen.findByText(conflictMessage)).toBeInTheDocument();
    expect(input).toHaveValue("Smoke");
    expect(input).toHaveAttribute("aria-invalid", "true");

    // Editing clears the inline error
    fireEvent.change(input, { target: { value: "Smoke v2" } });
    expect(screen.queryByText(conflictMessage)).not.toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "false");

    // Retrying with a non-conflicting name succeeds and closes the form
    await user.click(screen.getByRole("button", { name: "Create suite" }));
    expect(onCreateSuite).toHaveBeenLastCalledWith({
      name: "Smoke v2",
      description: "",
    });
    expect(
      screen.queryByPlaceholderText("New suite name"),
    ).not.toBeInTheDocument();
  });

  it("keeps rename input open with inline error when onRenameSuite fails", async () => {
    const user = userEvent.setup();
    const conflictMessage =
      "A suite named 'Smoke' already exists in this environment";
    const onRenameSuite = vi.fn().mockResolvedValueOnce(conflictMessage);

    render(
      <TagsAndSuitesDrawer
        open
        onClose={vi.fn()}
        suites={SUITES}
        tags={TAGS}
        onRenameSuite={onRenameSuite}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: "Rename Refund release gate" }),
    );
    const renameInput = screen.getByLabelText("Suite name");
    fireEvent.change(renameInput, { target: { value: "Smoke" } });
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText(conflictMessage)).toBeInTheDocument();
    expect(renameInput).toHaveValue("Smoke");
    expect(renameInput).toHaveAttribute("aria-invalid", "true");

    fireEvent.change(renameInput, { target: { value: "Smoke unique" } });
    expect(screen.queryByText(conflictMessage)).not.toBeInTheDocument();
  });
});
