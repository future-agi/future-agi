import { describe, expect, it } from "vitest";

import { isWriteVerbTool, toolAccess } from "../catalog-model";
import { toolAccess as pickerAccess } from "../tool-form";

// A tool named for a write verb never shows Read, even when the catalog API
// marks it read-only by mistake (GitHub's create_issue, merge_pull_request
// and add_issue_comment all read "Read" in the drawer). An access screen
// that calls a write a read is a trust problem.
const WRITE_TOOLS = [
  "create_issue",
  "create_pull_request",
  "merge_pull_request",
  "add_issue_comment",
  "update_contact",
  "delete_file",
  "remove_label",
  "post_message",
  "put_object",
  "patch_record",
  "send_email",
  "archive_channel",
  "refund_payment",
  "revoke_token",
  "close_issue",
  "fork_repository",
  "push_files",
  "edit_comment",
  "assign_reviewers",
  "createIssue",
  "github.create_issue",
  "github-prod__merge_pull_request",
];

const READ_TOOLS = [
  "list_events",
  "get_contact",
  "search_mail",
  "echo",
  "list_pages",
  "address_lookup",
  "creator_stats",
  "save",
];

describe("tools named for a write verb", () => {
  it.each(WRITE_TOOLS)("recognises %s as a write", (name) => {
    expect(isWriteVerbTool(name)).toBe(true);
  });

  it.each(READ_TOOLS)("does not mistake %s for a write", (name) => {
    expect(isWriteVerbTool(name)).toBe(false);
  });

  it.each(WRITE_TOOLS)(
    "shows %s as Write in the drawer even when marked read-only",
    (name) => {
      expect(toolAccess({ name, read_only: true })).toBe("Write");
      expect(toolAccess({ name }, { name, read_only: true })).toBe("Write");
      expect(toolAccess({ name, read_only: false })).toBe("Write");
    },
  );

  it.each(READ_TOOLS)("keeps %s as Read when marked read-only", (name) => {
    expect(toolAccess({ name, read_only: true })).toBe("Read");
  });

  it("still says nothing when nothing marks the tool", () => {
    expect(toolAccess({ name: "create_issue" })).toBeNull();
  });

  it("shows a write-verb tool as Write in the Try a tool picker too", () => {
    const allowed = { access: "allowed", name: "create_issue" };
    expect(
      pickerAccess({ listed: allowed, declared: { read_only: true } }).label,
    ).toBe("Write");
    expect(
      pickerAccess({
        listed: { access: "allowed", name: "list_issues" },
        declared: { read_only: true },
      }).label,
    ).toBe("Read");
  });
});
