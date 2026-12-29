import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import LeftMenu from "../LeftMenu";

const mocks = vi.hoisted(() => ({
  mutate: vi.fn(),
}));

vi.mock("@tanstack/react-query", () => ({
  useMutation: () => ({ mutate: mocks.mutate }),
}));

vi.mock("react-router", () => ({
  useParams: () => ({ id: "prompt-1" }),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    develop: {
      runPrompt: { getNameChange: () => "/prompts/prompt-1/name" },
    },
  },
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: { promptRenamed: "promptRenamed" },
  PropertyName: {
    originalName: "originalName",
    newName: "newName",
    propId: "propId",
  },
  trackEvent: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("../../TopMenuOptions/Versions", () => ({
  default: ({ onClose }) => (
    <div>
      <span>Versions panel</span>
      <button type="button" onClick={onClose}>
        Close versions
      </button>
    </div>
  ),
}));

vi.mock("../../../PromtSidebar/PromtLeftSidebar", () => ({
  default: () => null,
}));

const theme = createTheme();

function renderLeftMenu() {
  return render(
    <ThemeProvider theme={theme}>
      <LeftMenu
        versionList={[
          {
            templateVersion: "v1",
            isDraft: false,
          },
        ]}
        currentIndex={0}
        versionIndex={0}
        setVersionIndex={vi.fn()}
        setCurrentIndex={vi.fn()}
        handleDelete={vi.fn()}
        searchQuery=""
        setSearchQuery={vi.fn()}
        handleCreateDraft={vi.fn()}
        currentTitle="Prompt"
        setCurrentTitle={vi.fn()}
        setVersionList={vi.fn()}
      />
    </ThemeProvider>,
  );
}

describe("LeftMenu Versions drawer", () => {
  it("uses the shared right SideDrawer and restores focus when Versions closes", async () => {
    const user = userEvent.setup();
    renderLeftMenu();

    const versionsChip = screen.getByRole("button", { name: "V1" });
    versionsChip.focus();
    await user.click(versionsChip);

    expect(screen.getByText("Versions panel")).toBeInTheDocument();
    const paper = document.querySelector(".MuiDrawer-paper");
    expect(paper).toHaveClass("MuiDrawer-paperAnchorRight");
    expect(paper).toHaveAttribute("role", "dialog");
    expect(paper).toHaveAttribute("aria-modal", "true");
    expect(paper).toHaveStyle({ width: "480px", maxWidth: "100vw" });

    await user.click(screen.getByRole("button", { name: "Close versions" }));

    await waitFor(() => {
      expect(screen.queryByText("Versions panel")).not.toBeInTheDocument();
      expect(versionsChip).toHaveFocus();
    });
  });
});
