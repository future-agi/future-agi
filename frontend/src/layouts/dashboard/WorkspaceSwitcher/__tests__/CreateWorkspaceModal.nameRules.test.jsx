import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post },
  endpoints: { workspaces: { create: "/accounts/workspaces/" } },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../WorkspaceSuccess", () => ({ default: () => "Workspace created" }));

import CreateWorkspaceModal from "../CreateWorkspaceModal";
import { CreateWorkspaceValidation } from "../validation";
import { useCreateWorkspaceModal } from "../../states";

const REQUIRED = "Workspace name is required";
const TOO_LONG = "Use at most 255 characters";
const LONGEST_NAME = "a".repeat(255);

const nameField = () =>
  screen.getByRole("textbox", { name: /workspace name/i });

const submitName = async (name) => {
  render(<CreateWorkspaceModal />);
  fireEvent.change(nameField(), { target: { value: name } });
  await userEvent.click(
    screen.getByRole("button", { name: "Create workspace" }),
  );
};

describe("Create workspace dialog name rules", () => {
  beforeEach(() => {
    post.mockReset();
    post.mockResolvedValue({ data: { result: { workspace: { id: "ws-2" } } } });
    useCreateWorkspaceModal.getState().setOpen(true);
  });

  it.each([
    ["only spaces", "   ", REQUIRED],
    ["256 characters", "a".repeat(256), TOO_LONG],
  ])("shows an error under the field for %s", async (_case, name, message) => {
    await submitName(name);

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(nameField()).toBeInvalid();
    expect(nameField()).toHaveAccessibleDescription(message);
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["255 characters", LONGEST_NAME, LONGEST_NAME],
    ["a name with outer spaces", "  Team A  ", "Team A"],
    ["255 characters plus outer spaces", `  ${LONGEST_NAME}  `, LONGEST_NAME],
  ])("sends the trimmed name for %s", async (_case, name, sentName) => {
    await submitName(name);

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledWith("/accounts/workspaces/", {
      name: sentName,
    });
    expect(await screen.findByText("Workspace created")).toBeInTheDocument();
  });
});

describe("CreateWorkspaceValidation", () => {
  it.each([
    ["an empty name", "", REQUIRED],
    ["only spaces", "   ", REQUIRED],
    ["only tabs and line breaks", "\t\n", REQUIRED],
    ["256 characters", "a".repeat(256), TOO_LONG],
    ["256 characters plus outer spaces", ` ${"a".repeat(256)} `, TOO_LONG],
  ])("rejects %s with one message", (_case, name, message) => {
    const { success, error } = CreateWorkspaceValidation.safeParse({ name });

    expect(success).toBe(false);
    expect(error.issues.map((issue) => issue.message)).toEqual([message]);
  });

  it.each([
    ["one character", "a", "a"],
    ["spaces between words", " Team  A ", "Team  A"],
    ["255 characters plus outer spaces", `  ${LONGEST_NAME}  `, LONGEST_NAME],
  ])("accepts %s", (_case, name, parsedName) => {
    const { data } = CreateWorkspaceValidation.safeParse({ name });

    expect(data).toEqual({ name: parsedName });
  });
});
