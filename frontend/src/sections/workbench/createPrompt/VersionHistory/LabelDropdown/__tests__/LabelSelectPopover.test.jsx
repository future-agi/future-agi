/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const h = vi.hoisted(() => ({
  workspace: "ws-a",
  axios: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/utils/axios", () => ({
  default: h.axios,
  endpoints: {
    develop: {
      runPrompt: {
        promptLabels: "/prompt-labels/",
        createPromptLabel: "/prompt-labels/",
        assignMultipleLabels: "/prompt-labels/assign-multiple-labels/",
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "admin" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { DEPLOY: "DEPLOY" },
  RolePermission: { PROMPTS: { DEPLOY: { admin: true } } },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: h.workspace }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The dialog's own footer also holds a Save button.
vi.mock("src/components/ModalWrapper/ModalWrapper", () => ({
  default: ({ children }) => <div>{children}</div>,
}));

import LabelSelectPopover from "../LabelSelectPopover";

const popover = () => (
  <LabelSelectPopover
    open
    handleClose={vi.fn()}
    promptId="prompt-1"
    version="v1"
    versionId="version-1"
  />
);
const saveButton = () => screen.getByRole("button", { name: "Save" });
const labelRow = (name) => screen.findByRole("menuitem", { name });

beforeEach(() => {
  h.workspace = "ws-a";
  h.axios.get.mockReset().mockImplementation(async () => ({
    data: {
      next: null,
      results: [{ id: `id-${h.workspace}`, name: `label ${h.workspace}` }],
    },
  }));
  h.axios.post.mockReset().mockResolvedValue({ data: {} });
});

describe("LabelSelectPopover", () => {
  it("saves only labels picked in the current workspace", async () => {
    const { rerender } = render(popover());
    fireEvent.click(await labelRow("label ws-a"));
    expect(saveButton()).toBeEnabled();

    h.workspace = "ws-b";
    rerender(popover());

    expect(screen.queryByText("label ws-a")).not.toBeInTheDocument();
    expect(saveButton()).toBeDisabled();

    fireEvent.click(await labelRow("label ws-b"));
    fireEvent.click(saveButton());
    await waitFor(() =>
      expect(h.axios.post).toHaveBeenCalledWith(
        "/prompt-labels/assign-multiple-labels/",
        { template_version_id: "version-1", label_ids: ["id-ws-b"] },
      ),
    );
  });

  it("reads the labels again after one is created", async () => {
    h.axios.post.mockResolvedValue({ data: { id: "id-beta", name: "beta" } });
    render(popover());
    await labelRow("label ws-a");
    expect(h.axios.get).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Add custom tag" }));
    const input = screen.getByPlaceholderText("Enter tag name");
    fireEvent.change(input, { target: { value: "beta" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(h.axios.get).toHaveBeenCalledTimes(2));
    expect(h.axios.post).toHaveBeenCalledWith("/prompt-labels/", {
      name: "beta",
      type: "custom",
    });
  });
});
