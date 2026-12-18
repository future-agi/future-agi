import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import { mountDrawer, ui } from "./createAdmissionDrawer.fixture";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    develop: { experiment: { create: () => "/model-hub/experiments/v2/" } },
  },
}));
afterEach(() => {
  cleanup();
  ui.store.currentStep = 3;
});

const drawerPaper = () =>
  screen
    .getAllByRole("dialog")
    .find((el) => el.classList.contains("MuiDrawer-paper"));

describe("New experiment drawer on a phone", () => {
  it("sits above the app top bar below md and keeps 1099 from md up", () => {
    mountDrawer();
    const root = drawerPaper().closest(".MuiDrawer-root");
    const rules = rulesOf(root);
    // Phone and tablet: above the 48 px top bar (1100) and the header (1101),
    // under MUI's drawer (1200) and modal (1300) layers.
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    // md and up: the same layer as before, under the shell's own layers.
    expect(rules[MD_UP]?.["z-index"]).toBe("1099");
  });

  it("is a full-height sheet with square corners below md, rounded from md up", () => {
    mountDrawer();
    const paper = drawerPaper();
    const rules = rulesOf(paper);
    expect(rules.base.height).toBe("100dvh");
    expect(rules.base["border-radius"]).toBe("0");
    expect(rules[MD_UP]?.height).toBe("100vh");
    expect(rules[MD_UP]?.["border-radius"]).toBe("8px");
    // Title and Close live in the drawer, not behind the bar.
    expect(
      screen.getByRole("button", { name: "Close", exact: true }),
    ).toBeInTheDocument();
  });

  it("asks before discarding a draft, over the drawer, with Keep editing focused", async () => {
    ui.store.currentStep = 0;
    mountDrawer();
    fireEvent.change(
      await screen.findByRole("textbox", { name: /^Experiment name/ }),
      { target: { value: "Phone draft" } },
    );
    const drawerZ = Number(
      rulesOf(drawerPaper().closest(".MuiDrawer-root")).base["z-index"],
    );
    fireEvent.click(screen.getByRole("button", { name: "Close", exact: true }));
    const dialog = await screen.findByRole("dialog", {
      name: "Discard this draft?",
    });
    const dialogZ = Number(
      rulesOf(dialog.closest(".MuiDialog-root")).base["z-index"],
    );
    expect(dialogZ).toBeGreaterThan(drawerZ);
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Keep editing" }),
      ),
    );
  });
});
