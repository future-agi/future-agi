import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import WorkspaceAIProviders from "../WorkspaceAIProviders";

const h = vi.hoisted(() => ({ switchWorkspace: vi.fn(), isReady: true }));

// The real page reads, saves and deletes in the current workspace.
vi.mock("src/pages/dashboard/settings/AIProviders", () => ({
  default: () => <div>providers of the current workspace</div>,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-1",
    isReady: h.isReady,
    switchWorkspace: h.switchWorkspace,
  }),
}));

const pageOf = (workspaceId) =>
  `/dashboard/settings/workspace/${workspaceId}/ai-providers`;

function open(workspaceId) {
  render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[pageOf(workspaceId)]}>
        <Routes>
          <Route
            path={pageOf(":workspaceId")}
            element={<WorkspaceAIProviders />}
          />
        </Routes>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

afterEach(cleanup);

beforeEach(() => {
  h.isReady = true;
  h.switchWorkspace.mockReset().mockResolvedValue(undefined);
});

it("shows the providers on the current workspace's page", () => {
  open("ws-1");
  expect(
    screen.getByText("providers of the current workspace"),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Switch to this workspace" }),
  ).toBeNull();
});

it("never shows the current workspace's providers on another workspace's page, and offers to switch", async () => {
  open("ws-2");
  expect(screen.queryByText("providers of the current workspace")).toBeNull();
  fireEvent.click(
    screen.getByRole("button", { name: "Switch to this workspace" }),
  );
  expect(h.switchWorkspace).toHaveBeenCalledExactlyOnceWith("ws-2", "ws-1", {
    redirectTo: pageOf("ws-2"),
  });
});

it("can be pressed again after a refused switch", async () => {
  h.switchWorkspace.mockRejectedValue(new Error("refused"));
  open("ws-2");
  const button = screen.getByRole("button", {
    name: "Switch to this workspace",
  });
  fireEvent.click(button);
  expect(button).toBeDisabled();
  await waitFor(() => expect(button).toBeEnabled());
});

it("shows neither while the current workspace is not confirmed yet", () => {
  h.isReady = false;
  open("ws-1");
  expect(screen.queryByText("providers of the current workspace")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
});
