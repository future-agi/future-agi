import { describe, expect, it } from "vitest";
import { commentActions } from "../commentModel";

const root = { id: "comment", author: { id: "author" }, parent_id: null };
const noActions = {
  reply: false,
  react: false,
  resolve: false,
  edit: false,
  remove: false,
};

describe("comment response write permissions", () => {
  it("does not offer author actions on a read-only row", () => {
    expect(
      commentActions(root, {
        meId: "author",
        canView: false,
        canEdit: false,
        isAdmin: true,
      }),
    ).toEqual(noActions);
  });

  it("does not offer resolution to a mentioned viewer", () => {
    expect(
      commentActions(root, {
        meId: "viewer",
        canView: false,
        mentionedInThread: true,
      }),
    ).toEqual(noActions);
  });

  it("keeps author actions when the server allows writes", () => {
    expect(
      commentActions(root, { meId: "author", canView: true, canEdit: true }),
    ).toEqual({
      reply: true,
      react: true,
      resolve: true,
      edit: true,
      remove: true,
    });
  });
});
