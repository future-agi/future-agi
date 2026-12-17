import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import InvitesTable from "../InvitesTable";
import { sendResultsToReview } from "../resultReviewApi";

const transport = vi.hoisted(() => {
  const publicPost = vi.fn();
  return {
    post: vi.fn(),
    publicPost,
    create: vi.fn(() => ({ post: publicPost })),
  };
});
vi.mock("axios", () => ({ default: { create: transport.create } }));
vi.mock("src/utils/prototype", () => ({ isPrototypeMode: () => false }));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  annotationQueueEndpoints: {},
}));
vi.mock("src/utils/axios", () => ({
  default: transport,
  endpoints: {
    develop: {
      w4: {
        reviewLinkItem: (token, item) =>
          `/model-hub/review-links/${token}/items/${item}/`,
      },
    },
  },
}));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  default: () => <button type="button">Copy link</button>,
}));

describe("result review transport", () => {
  it("submits public answers through a client without session credentials", async () => {
    const { submitReviewLinkItem } = await import(
      "src/api/develop/review-links"
    );
    const body = { values: [{ label_id: "quality", value: { value: "up" } }] };
    transport.publicPost.mockResolvedValue({
      data: { result: { saved: true } },
    });
    const authenticatedCalls = transport.post.mock.calls.length;
    expect(await submitReviewLinkItem("capability", "item", body)).toEqual({
      saved: true,
    });
    expect(transport.create).toHaveBeenCalledWith(
      expect.objectContaining({
        withCredentials: false,
        headers: { Authorization: null },
      }),
    );
    expect(transport.publicPost).toHaveBeenCalledWith(
      "/model-hub/review-links/capability/items/item/",
      body,
    );
    expect(transport.post.mock.calls).toHaveLength(authenticatedCalls);
  });
  it("sends stable example identities to the dataset review endpoint", async () => {
    const payload = {
      mode: "rubric",
      run_id: "run",
      example_ids: ["example"],
      label_ids: ["quality"],
      name: "Quality",
    };
    transport.post.mockResolvedValue({
      data: { result: { queue_id: "queue", added: 1 } },
    });
    expect(await sendResultsToReview("dataset", payload)).toEqual({
      queue_id: "queue",
      added: 1,
    });
    expect(transport.post).toHaveBeenCalledWith(
      "/model-hub/datasets/dataset/result-reviews/",
      payload,
    );
  });

  it("offers copying only for the once-issued link, not a missing bearer", () => {
    render(
      <InvitesTable
        invites={[
          {
            id: "invite",
            email: "reviewer@example.test",
            status: "active",
            progress: { done: 0, total: 1 },
          },
        ]}
        onApprove={vi.fn()}
        onRevoke={vi.fn()}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Copy link" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Link shown only when created"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke" })).toBeInTheDocument();
  });
});
