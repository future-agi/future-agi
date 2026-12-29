import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor } from "src/utils/test-utils";

import type { NamedSuite } from "src/api/simulate-environments/namedSuites";
import GroupsBar from "../GroupsBar";

const SUITE_WITH_BEHIND: NamedSuite = {
  id: "suite-1",
  name: "Refund release gate",
  description: "Critical refund regressions",
  version: 3,
  scenario_keys: ["scn-1", "scn-2"],
  revs: {
    "scn-1": {
      revision: 2,
      digest: "sha256:aaa",
      suite_version_id: "sv-1",
      behind_latest: false,
    },
    "scn-2": {
      revision: 1,
      digest: "sha256:bbb",
      suite_version_id: "sv-1",
      behind_latest: true,
    },
  },
  updated_at: "2026-12-03T10:00:00Z",
};

const SUITE_CURRENT: NamedSuite = {
  id: "suite-2",
  name: "Smoke",
  description: "",
  version: 1,
  scenario_keys: ["scn-1"],
  revs: {
    "scn-1": {
      revision: 2,
      digest: "sha256:aaa",
      suite_version_id: "sv-2",
      behind_latest: false,
    },
  },
  updated_at: "2026-12-03T09:00:00Z",
};

const EMPTY_SUITE: NamedSuite = {
  id: "suite-empty",
  name: "Empty set",
  description: "",
  version: 1,
  scenario_keys: [],
  revs: {},
  updated_at: "2026-12-03T08:00:00Z",
};

describe("GroupsBar", () => {
  it("renders All scenarios N, suite pills with version in tooltip, behind-latest badge, and no duplicate Manage button", () => {
    render(
      <GroupsBar
        suites={[SUITE_WITH_BEHIND, SUITE_CURRENT]}
        totalCount={69}
        activeSuiteId={null}
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onOpenManager={vi.fn()}
      />,
    );

    expect(screen.getByText("Suites")).toBeInTheDocument();
    const allPill = screen.getByRole("button", { name: "All scenarios 69" });
    expect(allPill).toHaveAttribute("aria-pressed", "true");

    const refundPill = screen.getByRole("button", {
      name: /Refund release gate 2/,
    });
    expect(refundPill).toHaveAttribute("aria-pressed", "false");
    expect(refundPill).toHaveAttribute(
      "title",
      "Refund release gate · v3 · 1 scenario edited since pinned",
    );

    const smokePill = screen.getByRole("button", { name: "Smoke 1" });
    expect(smokePill).toHaveAttribute("aria-pressed", "false");
    expect(smokePill).toHaveAttribute("title", "Smoke · v1");

    expect(screen.getByTestId("suite-behind-badge-suite-1")).toHaveTextContent(
      "1 newer",
    );
    expect(
      screen.queryByTestId("suite-behind-badge-suite-2"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Manage" }),
    ).not.toBeInTheDocument();
  });

  it("selects a suite pill and clears selection when clicked again or All scenarios is clicked", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();

    const { rerender } = render(
      <GroupsBar
        suites={[SUITE_WITH_BEHIND, SUITE_CURRENT]}
        totalCount={69}
        activeSuiteId={null}
        onSelect={onSelect}
        onCreate={vi.fn()}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /Refund release gate 2/ }),
    );
    expect(onSelect).toHaveBeenCalledWith("suite-1");

    onSelect.mockClear();
    rerender(
      <GroupsBar
        suites={[SUITE_WITH_BEHIND, SUITE_CURRENT]}
        totalCount={69}
        activeSuiteId="suite-1"
        onSelect={onSelect}
        onCreate={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", { name: /Refund release gate 2/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.getByRole("button", { name: "All scenarios 69" }),
    ).toHaveAttribute("aria-pressed", "false");

    await user.click(
      screen.getByRole("button", { name: /Refund release gate 2/ }),
    );
    expect(onSelect).toHaveBeenCalledWith(null);

    onSelect.mockClear();
    await user.click(screen.getByRole("button", { name: "All scenarios 69" }));
    expect(onSelect).toHaveBeenCalledWith(null);
  });

  it("shows behind-latest summary, Pin latest button, and Run action for the active suite", async () => {
    const user = userEvent.setup();
    const onPinLatest = vi.fn();
    const onRunSuite = vi.fn();

    render(
      <GroupsBar
        suites={[SUITE_WITH_BEHIND, EMPTY_SUITE]}
        totalCount={69}
        activeSuiteId="suite-1"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onPinLatest={onPinLatest}
        onRunSuite={onRunSuite}
      />,
    );

    expect(screen.getByText("1 newer than v3")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Pin latest" }));
    expect(onPinLatest).toHaveBeenCalledWith(SUITE_WITH_BEHIND, ["scn-2"]);

    await user.click(
      screen.getByRole("button", { name: "Run Refund release gate" }),
    );
    expect(onRunSuite).toHaveBeenCalledWith(SUITE_WITH_BEHIND);
  });

  it("disables Run button when the active suite has zero scenarios", () => {
    render(
      <GroupsBar
        suites={[EMPTY_SUITE]}
        totalCount={69}
        activeSuiteId="suite-empty"
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onRunSuite={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", { name: "Run Empty set" }),
    ).toBeDisabled();
  });

  it("creates a new suite via the + New suite popover and reflects filtered count label", async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn();

    const { rerender } = render(
      <GroupsBar
        suites={[]}
        totalCount={10}
        activeSuiteId={null}
        selectedCount={3}
        onSelect={vi.fn()}
        onCreate={onCreate}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New suite" }));
    expect(
      screen.getByText(/Starts with the 3 selected scenarios/),
    ).toBeInTheDocument();

    const createButton = screen.getByRole("button", { name: "Create suite" });
    expect(createButton).toBeDisabled();

    const input = screen.getByPlaceholderText("Refund release gate");
    await user.type(input, "  Billing gate  ");
    expect(createButton).toBeEnabled();

    await user.click(createButton);
    expect(onCreate).toHaveBeenCalledWith("Billing gate");

    rerender(
      <GroupsBar
        suites={[]}
        totalCount={10}
        activeSuiteId={null}
        selectedCount={0}
        filteredCount={5}
        onSelect={vi.fn()}
        onCreate={onCreate}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Save 5 as suite" }),
    ).toBeInTheDocument();

    rerender(
      <GroupsBar
        suites={[SUITE_WITH_BEHIND]}
        totalCount={10}
        activeSuiteId="suite-1"
        selectedCount={0}
        filteredCount={5}
        onSelect={vi.fn()}
        onCreate={onCreate}
      />,
    );
    expect(
      screen.getByRole("button", { name: "New suite" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save 5 as suite" }),
    ).not.toBeInTheDocument();
  });

  it("hides mutation controls in readOnly mode", () => {
    render(
      <GroupsBar
        suites={[SUITE_WITH_BEHIND]}
        totalCount={10}
        activeSuiteId="suite-1"
        readOnly
        onSelect={vi.fn()}
        onCreate={vi.fn()}
        onPinLatest={vi.fn()}
        onRunSuite={vi.fn()}
      />,
    );

    expect(
      screen.queryByRole("button", { name: "New suite" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Pin latest" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run Refund release gate" }),
    ).toBeDisabled();
  });

  it("awaits onCreate, keeps the popover open with inline error on failure, and closes only on success", async () => {
    const user = userEvent.setup();
    const conflictMessage =
      "A suite named 'Smoke' already exists in this environment";
    let resolvePending: (value: string) => void = () => {};
    const onCreate = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<string>((resolve) => {
            resolvePending = resolve;
          }),
      )
      .mockResolvedValueOnce(true);

    render(
      <GroupsBar
        suites={[SUITE_CURRENT]}
        totalCount={10}
        activeSuiteId={null}
        onSelect={vi.fn()}
        onCreate={onCreate}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New suite" }));
    const input = screen.getByPlaceholderText("Refund release gate");
    await user.type(input, "Smoke");
    await user.click(screen.getByRole("button", { name: "Create suite" }));

    // While pending, popover remains open and actions are disabled.
    expect(screen.getByRole("button", { name: "Create suite" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();

    resolvePending(conflictMessage);

    expect(await screen.findByText(conflictMessage)).toBeInTheDocument();
    expect(input).toHaveValue("Smoke");
    expect(input).toHaveAttribute("aria-invalid", "true");

    // Typing clears the inline error.
    await user.type(input, " v2");
    expect(screen.queryByText(conflictMessage)).not.toBeInTheDocument();

    // Succeeding closes and clears the popover.
    await user.click(screen.getByRole("button", { name: "Create suite" }));
    expect(onCreate).toHaveBeenLastCalledWith("Smoke v2");
    await waitFor(() =>
      expect(
        screen.queryByPlaceholderText("Refund release gate"),
      ).not.toBeInTheDocument(),
    );
  });
});
