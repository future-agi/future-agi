import type { ComponentType, ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import RunPlanDrawer from "../RunPlanDrawer";
import RunPlanFooter from "../dialog/RunPlanFooter";

type DrawerProps = {
  open: boolean;
  request?: number;
  heading?: string;
  onClose: () => void;
  footer: (close: () => void) => ReactNode;
  children: (close: () => void) => ReactNode;
};

const TypedRunPlanDrawer =
  RunPlanDrawer as unknown as ComponentType<DrawerProps>;

describe("RunPlanFooter", () => {
  it("keeps both buttons on the right and Run one width across its label changes", () => {
    const onCancel = vi.fn();
    const onRun = vi.fn();

    const renderFooter = ({
      runLabel,
      canSubmit,
      pairChecking,
    }: {
      runLabel: string;
      canSubmit: boolean;
      pairChecking: boolean;
    }) => (
      <TypedRunPlanDrawer
        open
        request={1}
        heading="Run plan"
        onClose={vi.fn()}
        footer={() => (
          <RunPlanFooter
            runLabel={runLabel}
            canSubmit={canSubmit}
            submitting={false}
            pairChecking={pairChecking}
            onCancel={onCancel}
            onRun={onRun}
          />
        )}
      >
        {() => <div>Body</div>}
      </TypedRunPlanDrawer>
    );

    const { rerender } = render(
      renderFooter({
        runLabel: "Checking…",
        canSubmit: false,
        pairChecking: true,
      }),
    );

    const footer = screen.getByTestId("run-plan-drawer-footer");
    const cancel = within(footer).getByRole("button", { name: "Cancel" });
    const run = within(footer).getByTestId("run-submit");

    expect(run).toHaveTextContent("Checking…");
    expect(run).toBeDisabled();
    expect(getComputedStyle(footer).justifyContent).toBe("flex-end");
    expect(getComputedStyle(cancel).marginRight).not.toBe("auto");
    expect(getComputedStyle(run).minWidth).toBe("144px");
    expect(
      Boolean(
        cancel.compareDocumentPosition(run) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);

    rerender(
      renderFooter({
        runLabel: "Run 100 scenarios",
        canSubmit: true,
        pairChecking: false,
      }),
    );

    const cancelAfter = within(footer).getByRole("button", { name: "Cancel" });
    const runAfter = within(footer).getByTestId("run-submit");

    expect(cancelAfter).toBe(cancel);
    expect(runAfter).toHaveTextContent("Run 100 scenarios");
    expect(runAfter).toBeEnabled();
    expect(getComputedStyle(runAfter).minWidth).toBe("144px");
    expect(
      Boolean(
        cancelAfter.compareDocumentPosition(runAfter) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
  });

  it("triggers onCancel and onRun independently", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const onRun = vi.fn();

    render(
      <RunPlanFooter
        runLabel="Run 100 scenarios"
        canSubmit
        submitting={false}
        pairChecking={false}
        onCancel={onCancel}
        onRun={onRun}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onRun).not.toHaveBeenCalled();

    await user.click(screen.getByTestId("run-submit"));
    expect(onRun).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });
});
