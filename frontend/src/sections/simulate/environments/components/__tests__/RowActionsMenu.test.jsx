import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import RowActionsMenu from "../RowActionsMenu";
import {
  AWAITING_APPROVAL_TOOLTIP,
  ENV_STATUS,
  ROW_ACTION_LABEL,
  STALE_BUILD_TOOLTIP,
} from "../../myEnvironments.constants";

const openFor = (row, props = {}) => {
  const anchorEl = document.createElement("button");
  document.body.appendChild(anchorEl);
  render(
    <RowActionsMenu
      menuFor={{ row, anchorEl }}
      onClose={() => {}}
      {...props}
    />,
  );
};

describe("RowActionsMenu", () => {
  it.each([ENV_STATUS.BUILDING, ENV_STATUS.FINALIZING, ENV_STATUS.CANCELLING])(
    "disables Run while the environment is %s, and does not offer a re-run",
    (status) => {
      openFor({ id: "env-1", status, runsTotal: 2 });
      const item = screen.getByRole("menuitem", { name: ROW_ACTION_LABEL.run });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(screen.queryByText(ROW_ACTION_LABEL.rerun)).toBeNull();
    },
  );

  it("has nothing to run until a design is approved", async () => {
    openFor({ id: "env-1", status: ENV_STATUS.AWAITING_APPROVAL, runsTotal: 2 });
    const item = screen.getByRole("menuitem", { name: ROW_ACTION_LABEL.run });
    expect(item).toHaveAttribute("aria-disabled", "true");
    fireEvent.mouseOver(item.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      AWAITING_APPROVAL_TOOLTIP,
    );
  });

  it("enables Re-run for a completed environment that already has runs", () => {
    openFor({ id: "env-1", status: ENV_STATUS.COMPLETED, runsTotal: 2 });
    const item = screen.getByRole("menuitem", { name: ROW_ACTION_LABEL.rerun });
    expect(item).not.toHaveAttribute("aria-disabled", "true");
  });

  it("keeps Open and disables Run with stale-build guidance for a stale failed build", async () => {
    const onOpen = vi.fn();
    const row = {
      id: "env-stale",
      status: ENV_STATUS.FAILED,
      staleBuild: true,
      runsTotal: 0,
    };
    openFor(row, { onOpen });

    const openItem = screen.getByRole("menuitem", {
      name: ROW_ACTION_LABEL.open,
    });
    expect(screen.queryByText("Retry build")).toBeNull();
    fireEvent.click(openItem);
    expect(onOpen).toHaveBeenCalledWith(row);

    const runItem = screen.getByRole("menuitem", {
      name: ROW_ACTION_LABEL.run,
    });
    expect(runItem).toHaveAttribute("aria-disabled", "true");
    fireEvent.mouseOver(runItem.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      STALE_BUILD_TOOLTIP,
    );
  });
});
