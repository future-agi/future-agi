// A Viewer reads the labels and notes of an item; the server refuses them
// every score and label. The queue answer is the one the for-source route
// gives (futureagi/model_hub/tests/test_annotation_queues_ch_sources.py).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import axios from "src/utils/axios";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import AnnotationSidebarContent from "../AnnotationSidebarContent";

const TRACE = "858095ba-174e-5b62-a885-8e1b81732aaa";
const LABEL = "0b7fb9b6-19a5-4f1e-8df0-3a0f0c3a1d01";
const ENTRY = {
  queue: {
    id: "35e2cd47-8c35-4b75-92e5-7e9db42de420",
    name: "Default - hand-support",
    instructions: "",
    is_default: true,
  },
  item: null,
  labels: [
    {
      id: LABEL,
      name: "Quality",
      type: "text",
      settings: { placeholder: "", min_length: 0, max_length: 500 },
      description: "",
      allow_notes: false,
      required: false,
      order: 0,
    },
  ],
  existing_scores: { [LABEL]: { text: "Clear answer" } },
  existing_notes: "Checked with the customer",
  existing_label_notes: {},
  span_notes: [],
  span_notes_source_id: null,
};
const reason = (action) =>
  `Viewers can't ${action}. Ask a workspace admin for Member access.`;

const openAs = async (role, entries = [ENTRY]) => {
  axios.get.mockResolvedValue({ data: { status: true, result: entries } });
  const onAddLabel = vi.fn();
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <AnnotationSidebarContent
        sources={[{ sourceType: "trace", sourceId: TRACE }]}
        onClose={vi.fn()}
        onAddLabel={onAddLabel}
      />
    </AuthContext.Provider>,
  );
  await screen.findByText(
    entries.length ? "Default - hand-support" : "No labels assigned yet",
  );
  return onAddLabel;
};
const save = () => screen.getByRole("button", { name: /^Save/ });
const addLabel = () => screen.getByRole("button", { name: /^add label$/i });

beforeEach(() => {
  vi.spyOn(axios, "get");
  vi.spyOn(axios, "post").mockResolvedValue({
    data: { status: true, result: { scores: [], failed_labels: [] } },
  });
});
afterEach(() => {
  axios.get.mockRestore();
  axios.post.mockRestore();
});

describe("the Annotate panel for a Viewer", () => {
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "shows the labels and notes, and saves nothing (%s)",
    async (role) => {
      const onAddLabel = await openAs(role);

      expect(
        await screen.findByDisplayValue("Clear answer"),
      ).toBeInTheDocument();
      const notes = screen.getByDisplayValue("Checked with the customer");
      expect(save()).toBeDisabled();
      // Not "can't annotate": a queue's own page takes a Viewer's answers when
      // they annotate that queue
      // (futureagi/model_hub/tests/test_annotation_workflow_api.py,
      // test_workspace_viewer_queue_annotator_can_submit_and_complete_assigned_item).
      expect(
        screen.getByLabelText(reason("save annotations here")),
      ).toBeInTheDocument();
      expect(addLabel()).toBeDisabled();
      expect(screen.getByLabelText(reason("add labels"))).toBeInTheDocument();
      // The shortcut saves without the button.
      fireEvent.keyDown(notes, { key: "Enter", metaKey: true });
      expect(axios.post).not.toHaveBeenCalled();
      expect(onAddLabel).not.toHaveBeenCalled();
    },
  );

  it("keeps Add label off while there are none", async () => {
    await openAs("workspace_viewer", []);
    expect(addLabel()).toBeDisabled();
    expect(screen.getByLabelText(reason("add labels"))).toBeInTheDocument();
  });
});

describe("the Annotate panel for somebody who may write", () => {
  // Without a role the account is still loading: nothing is held back.
  it.each(["Owner", "Admin", "Member", "workspace_member", undefined])(
    "saves and adds a label (role %s)",
    async (role) => {
      const onAddLabel = await openAs(role);

      expect(screen.queryByLabelText(/^Viewers can't/)).toBeNull();
      fireEvent.click(addLabel());
      expect(onAddLabel).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(save()).toBeEnabled());
      fireEvent.click(save());
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      expect(axios.post.mock.calls[0][1].scores[0].label_id).toBe(LABEL);
    },
  );
});
