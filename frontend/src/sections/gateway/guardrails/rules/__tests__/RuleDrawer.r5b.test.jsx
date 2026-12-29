import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import RuleDrawer from "../RuleDrawer";
import StoredRuleDrawer from "../StoredRuleDrawer";
import { CATALOG } from "../../catalog";

// One confirm (D4): the remove confirm is not a dialog inside the drawer's
// dialog; the drawer steps aside while it shows.
const layers = () =>
  screen.queryAllByRole("dialog", { hidden: true }).map((d) => d.textContent);

describe("R5b remove confirm is one layer", () => {
  it("RuleDrawer: the drawer steps aside, Cancel brings it back", async () => {
    const user = userEvent.setup();
    const meta = CATALOG.find((c) => c.name === "pii-detection");
    render(
      <RuleDrawer
        open
        meta={meta}
        row={{ id: "pii-detection", label: "PII detection", check: {} }}
        onClose={() => {}}
        onSave={() => {}}
        onRemove={vi.fn().mockResolvedValue({})}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove rule?" });
    await waitFor(() => expect(layers()).toHaveLength(1));
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(
      await screen.findByRole("dialog", { name: "PII detection" }),
    ).toBeInTheDocument();
  });

  it("StoredRuleDrawer: the drawer steps aside while the confirm shows", async () => {
    const user = userEvent.setup();
    render(
      <StoredRuleDrawer
        open
        row={{
          id: "pii-detection",
          label: "PII detection",
          enabled: true,
          check: {},
        }}
        meta={{}}
        canEdit
        enforced
        onClose={() => {}}
        onTurnOff={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Remove" }));
    await screen.findByRole("dialog", { name: "Remove check?" });
    await waitFor(() => expect(layers()).toHaveLength(1));
  });
});
