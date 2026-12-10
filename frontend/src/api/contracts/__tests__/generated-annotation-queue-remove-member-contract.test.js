import { afterEach, describe, expect, it, vi } from "vitest";

// The generated client is called for real; the mutator stands in for the
// network so the request it builds can be checked.
vi.mock("../openapi-mutator", () => ({
  apiMutator: vi.fn(async () => ({ status: 200, data: {}, headers: {} })),
}));

import { apiMutator } from "../openapi-mutator";
import { modelHubAnnotationQueuesRemoveMember } from "src/generated/api-contracts/api";
import {
  ModelHubAnnotationQueuesRemoveMemberBody,
  ModelHubAnnotationQueuesRemoveMemberResponse,
} from "src/generated/api-contracts/api.zod";

const QUEUE_ID = "3f0c2b9e-5d41-4c8a-9b7e-2a6d1e0f4c13";
const MEMBER_ID = "8a1d4e6f-0b2c-4d3e-8f5a-6b7c9d0e1f23";

afterEach(() => vi.clearAllMocks());

describe("generated annotation queue remove-member contract", () => {
  it("posts the membership id to the remove-member route", async () => {
    await modelHubAnnotationQueuesRemoveMember(QUEUE_ID, {
      member_id: MEMBER_ID,
    });

    expect(apiMutator).toHaveBeenCalledTimes(1);
    const [url, options] = apiMutator.mock.calls[0];
    expect(url).toBe(`/model-hub/annotation-queues/${QUEUE_ID}/remove-member/`);
    expect(options.method).toBe("POST");
    expect(options.headers["Content-Type"]).toBe("application/json");
    expect(JSON.parse(options.body)).toEqual({ member_id: MEMBER_ID });
  });

  it("requires a membership uuid in the body", () => {
    const body = ModelHubAnnotationQueuesRemoveMemberBody;
    expect(body.safeParse({ member_id: MEMBER_ID }).success).toBe(true);
    expect(body.safeParse({}).success).toBe(false);
    expect(body.safeParse({ member_id: "not-a-uuid" }).success).toBe(false);
  });

  it("reads the removed membership id from the response", () => {
    const payload = {
      status: true,
      result: { removed: true, member_id: MEMBER_ID },
    };
    const response = ModelHubAnnotationQueuesRemoveMemberResponse;
    expect(response.parse(payload)).toEqual(payload);
  });
});
