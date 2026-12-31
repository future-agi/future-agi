// The Actions menu of the voice window. The server refuses a Viewer the three
// actions that write; Annotate also reads what others noted, and the download
// needs no request.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen } from "src/utils/test-utils";
import VoiceActionsDropdown from "../VoiceActionsDropdown";

const WRITES = [
  ["Add to annotation queue", "add to an annotation queue", "queue"],
  ["Move to dataset", "add to a dataset", "dataset"],
  ["Add tags", "add tags", "tags"],
];
const READS = [
  ["Annotate", "annotate"],
  ["Download raw data", "download"],
];

const openAs = (role) => {
  const onAction = vi.fn();
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <VoiceActionsDropdown onAction={onAction} />
    </AuthContext.Provider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Actions" }));
  return onAction;
};
const item = (name) => screen.getByRole("menuitem", { name });

describe("voice Actions menu", () => {
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "lists what writes switched off, with the reason, for a %s",
    (role) => {
      const onAction = openAs(role);
      for (const [name, action] of WRITES) {
        expect(item(name)).toHaveAttribute("aria-disabled", "true");
        expect(item(name)).toHaveAttribute(
          "title",
          `Viewers can't ${action}. Ask a workspace admin for Member access.`,
        );
        fireEvent.click(item(name));
      }
      expect(onAction).not.toHaveBeenCalled();
      expect(screen.getByRole("menu")).toBeInTheDocument();
    },
  );

  it.each(READS)("keeps %s on for a Viewer", (name, id) => {
    const onAction = openAs("workspace_viewer");
    expect(item(name)).not.toHaveAttribute("aria-disabled");
    fireEvent.click(item(name));
    expect(onAction).toHaveBeenCalledWith(id);
  });

  // Without a role the account is still loading: nothing is held back.
  it.each(["Owner", "Admin", "Member", "workspace_member", undefined])(
    "keeps everything on for role %s",
    (role) => {
      const onAction = openAs(role);
      for (const [name] of [...WRITES, ...READS])
        expect(item(name)).not.toHaveAttribute("aria-disabled");
      fireEvent.click(item("Move to dataset"));
      expect(onAction).toHaveBeenCalledWith("dataset");
    },
  );
});
