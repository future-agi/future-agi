import { beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { fetchAssignments, fetchDatasetComments } from "../row-collab";
import { patchCorrection, postCorrection } from "../review";
import {
  approveInvite,
  revokeInvite,
  sendInvites,
  submitReviewLinkItem,
} from "../review-links";

describe("endpoints.develop.w4 wiring", () => {
  const datasetId = "11111111-1111-4111-8111-111111111111";
  const rowId = "22222222-2222-4222-8222-222222222222";
  const commentId = "33333333-3333-4333-8333-333333333333";
  const assignmentId = "44444444-4444-4444-8444-444444444444";
  const correctionId = "55555555-5555-4555-8555-555555555555";
  const queueId = "66666666-6666-4666-8666-666666666666";
  const inviteId = "77777777-7777-4777-8777-777777777777";
  const itemId = "88888888-8888-4888-8888-888888888888";
  const linkSlug = "sample-review-link";

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("exposes all 12 W4 route builders under endpoints.develop.w4", () => {
    expect(endpoints.develop.w4).toBeDefined();
    expect(endpoints.develop.w4.datasetComments(datasetId)).toBe(
      `/model-hub/datasets/${datasetId}/comments/`,
    );
    expect(endpoints.develop.w4.rowComments(datasetId, rowId)).toBe(
      `/model-hub/datasets/${datasetId}/rows/${rowId}/comments/`,
    );
    expect(endpoints.develop.w4.rowComment(datasetId, rowId, commentId)).toBe(
      `/model-hub/datasets/${datasetId}/rows/${rowId}/comments/${commentId}/`,
    );
    expect(endpoints.develop.w4.assignments(datasetId)).toBe(
      `/model-hub/datasets/${datasetId}/assignments/`,
    );
    expect(endpoints.develop.w4.assignment(datasetId, assignmentId)).toBe(
      `/model-hub/datasets/${datasetId}/assignments/${assignmentId}/`,
    );
    expect(endpoints.develop.w4.translate(datasetId)).toBe(
      `/model-hub/datasets/${datasetId}/translate/`,
    );
    expect(endpoints.develop.w4.corrections(datasetId)).toBe(
      `/model-hub/datasets/${datasetId}/corrections/`,
    );
    expect(endpoints.develop.w4.correction(datasetId, correctionId)).toBe(
      `/model-hub/datasets/${datasetId}/corrections/${correctionId}/`,
    );
    expect(endpoints.develop.w4.invites(queueId)).toBe(
      `/model-hub/annotation-queues/${queueId}/invites/`,
    );
    expect(endpoints.develop.w4.invite(queueId, inviteId)).toBe(
      `/model-hub/annotation-queues/${queueId}/invites/${inviteId}/`,
    );
    expect(endpoints.develop.w4.reviewLink(linkSlug)).toBe(
      `/model-hub/review-links/${linkSlug}/`,
    );
    expect(endpoints.develop.w4.reviewLinkItem(linkSlug, itemId)).toBe(
      `/model-hub/review-links/${linkSlug}/items/${itemId}/`,
    );
  });

  it("calls wired W4 routes from row-collab.js, review.js, and review-links.js without throwing TypeError", async () => {
    const getSpy = vi
      .spyOn(axios, "get")
      .mockResolvedValue({ data: { result: { ok: true } } });
    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { result: { ok: true } } });
    const patchSpy = vi
      .spyOn(axios, "patch")
      .mockResolvedValue({ data: { result: { ok: true } } });
    const deleteSpy = vi
      .spyOn(axios, "delete")
      .mockResolvedValue({ data: { result: { ok: true } } });

    await fetchDatasetComments(datasetId);
    expect(getSpy).toHaveBeenCalledWith(
      `/model-hub/datasets/${datasetId}/comments/`,
      { params: {} },
    );

    await fetchAssignments(datasetId, { assignee: "me" });
    expect(getSpy).toHaveBeenCalledWith(
      `/model-hub/datasets/${datasetId}/assignments/`,
      { params: expect.objectContaining({ assignee: "me" }) },
    );

    await postCorrection(datasetId, { row_id: rowId });
    expect(postSpy).toHaveBeenCalledWith(
      `/model-hub/datasets/${datasetId}/corrections/`,
      { row_id: rowId },
    );

    await patchCorrection(datasetId, correctionId, { status: "approved" });
    expect(patchSpy).toHaveBeenCalledWith(
      `/model-hub/datasets/${datasetId}/corrections/${correctionId}/`,
      { status: "approved" },
    );

    await sendInvites(queueId, { emails: ["reviewer@example.com"] });
    expect(postSpy).toHaveBeenCalledWith(
      `/model-hub/annotation-queues/${queueId}/invites/`,
      { emails: ["reviewer@example.com"] },
    );

    await approveInvite(queueId, inviteId);
    expect(patchSpy).toHaveBeenCalledWith(
      `/model-hub/annotation-queues/${queueId}/invites/${inviteId}/`,
      { approve: true },
    );

    await revokeInvite(queueId, inviteId);
    expect(deleteSpy).toHaveBeenCalledWith(
      `/model-hub/annotation-queues/${queueId}/invites/${inviteId}/`,
    );

    expect(typeof submitReviewLinkItem).toBe("function");
  });
});
