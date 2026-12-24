// The view tabs of the trace, voice and chat windows for a Viewer. The server
// refuses them every change of a saved view, their own included, and the chat
// that builds an Imagine view (futureagi/tracer/tests/
// test_viewer_saved_view_writes.py).
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen } from "src/utils/test-utils";
import DrawerToolbar from "../DrawerToolbar";

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isEE: false }),
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon, onClick }) => (
    <span data-icon={icon} onClick={onClick} aria-hidden />
  ),
}));

const VIEW = "858095ba-174e-5b62-a885-8e1b81732aaa";
// As the windows make their tabs, one from a saved Imagine view.
const TRACE_TAB = { id: "trace", label: "Trace", isDefault: true };
const SAVED_TAB = {
  id: VIEW,
  label: "Latency overview",
  isDefault: false,
  config: { widgets: [], conversation_id: null },
  visibility: "personal",
  tabType: "imagine",
};
const UNSAVED_TAB = {
  id: "__new_imagine__",
  label: "Imagine",
  isDefault: false,
  tabType: "imagine",
};

const calls = {
  onTabChange: vi.fn(),
  onCloseTab: vi.fn(),
  onCreateTab: vi.fn(),
  onCreateImagineTab: vi.fn(),
  onReorderTabs: vi.fn(),
};
const openAs = (role) =>
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <DrawerToolbar
        tabs={[TRACE_TAB, SAVED_TAB, UNSAVED_TAB]}
        activeTabId="trace"
        {...calls}
      />
    </AuthContext.Provider>,
  );
const tab = (name) => screen.getByRole("tab", { name });
const closeOf = (name) =>
  tab(name).querySelector('[data-icon="solar:close-linear"]');
const button = (name) => screen.getByRole("button", { name });
const reason = (action) =>
  `Viewers can't ${action}. Ask a workspace admin for Member access.`;

beforeEach(() => Object.values(calls).forEach((call) => call.mockClear()));

describe("view tabs for a Viewer", () => {
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "open, and are not closed, created or built by a %s",
    (role) => {
      openAs(role);

      fireEvent.click(tab("Latency overview"));
      expect(calls.onTabChange).toHaveBeenCalledWith(VIEW);
      expect(closeOf("Latency overview")).toBeNull();
      // Nothing to drag: the wrapper of a sortable tab is a button.
      expect(tab("Latency overview").closest('[role="button"]')).toBeNull();

      const plus = button("Create new view");
      expect(plus).toHaveAttribute("aria-disabled", "true");
      expect(plus).toHaveAttribute("title", reason("save or share views"));
      fireEvent.click(plus);
      const imagine = button(reason("build views with Imagine"));
      expect(imagine).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(imagine);
      expect(calls.onCreateTab).not.toHaveBeenCalled();
      expect(calls.onCreateImagineTab).not.toHaveBeenCalled();
    },
  );

  it("still close when they are not saved yet", () => {
    openAs("workspace_viewer");
    fireEvent.click(closeOf("Imagine"));
    expect(calls.onCloseTab).toHaveBeenCalledWith("__new_imagine__");
  });
});

describe("view tabs for somebody who may write", () => {
  // Without a role the account is still loading: nothing is held back.
  it.each(["Owner", "Admin", "Member", "workspace_member", undefined])(
    "are closed, created and built (role %s)",
    (role) => {
      openAs(role);

      fireEvent.click(closeOf("Latency overview"));
      expect(calls.onCloseTab).toHaveBeenCalledWith(VIEW);
      expect(tab("Latency overview").closest('[role="button"]')).not.toBeNull();
      fireEvent.click(button("Create new view"));
      expect(calls.onCreateTab).toHaveBeenCalledTimes(1);
      const imagine = button("Imagine with AI");
      expect(imagine).not.toHaveAttribute("aria-disabled");
      fireEvent.click(imagine);
      expect(calls.onCreateImagineTab).toHaveBeenCalledTimes(1);
    },
  );
});
