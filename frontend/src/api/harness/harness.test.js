import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ data: { ok: true } })),
    post: vi.fn(() => Promise.resolve({ data: { ok: true } })),
  },
}));

import axios from "src/utils/axios";
import {
  cancelHarnessJob,
  createHarnessJob,
  getHarnessJob,
  harnessIdempotencyKey,
  listHarnessChatHistory,
  sendHarnessConversationMessage,
} from "./harness";

const JOB_ID = "d1fd7560-0143-4cb8-88ed-36518b848cbf";
const URL = `/simulate/api/harness-jobs/${JOB_ID}/cancel/`;

describe("cancelHarnessJob", () => {
  beforeEach(() => {
    axios.post.mockClear();
  });

  // The endpoint is runtimeRequestValidation: true against HarnessJobAction. Sending no
  // body makes the validator parse `undefined` and reject before the request is sent,
  // which is indistinguishable in the UI from a dead button.
  it("always sends an object body", async () => {
    await cancelHarnessJob(JOB_ID);
    expect(axios.post).toHaveBeenCalledWith(URL, {});
  });

  it("includes a reason when one is given", async () => {
    await cancelHarnessJob(JOB_ID, "took too long");
    expect(axios.post).toHaveBeenCalledWith(URL, { reason: "took too long" });
  });

  it("omits an empty or whitespace reason rather than sending it", async () => {
    await cancelHarnessJob(JOB_ID, "   ");
    expect(axios.post).toHaveBeenCalledWith(URL, {});
  });

  it("keeps reason within the contract's 500 character limit", async () => {
    await cancelHarnessJob(JOB_ID, "x".repeat(600));
    const [, body] = axios.post.mock.calls[0];
    expect(body.reason).toHaveLength(500);
  });
});

describe("createHarnessJob", () => {
  beforeEach(() => {
    axios.post.mockClear();
  });

  it("sends the create request with an explicit idempotency key", async () => {
    const payload = { schema_version: "futureagi.harness-job.v1" };
    await createHarnessJob(payload, "test-create-key");
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-jobs/",
      payload,
      { headers: { "Idempotency-Key": "test-create-key" } },
    );
  });

  it("can create a key when randomUUID is unavailable", () => {
    const originalCrypto = globalThis.crypto;
    Object.defineProperty(globalThis, "crypto", {
      configurable: true,
      value: {},
    });
    try {
      expect(harnessIdempotencyKey()).toMatch(/^harness-[a-z0-9]+-[a-z0-9]+$/);
    } finally {
      Object.defineProperty(globalThis, "crypto", {
        configurable: true,
        value: originalCrypto,
      });
    }
  });
});

describe("harnessIdempotencyKey without randomUUID", () => {
  // A self-hosted install served over plain HTTP is not a secure context: the browser
  // has getRandomValues but no randomUUID. The key is still a version 4 UUID there.
  it("makes a version 4 UUID from getRandomValues", () => {
    const originalCrypto = globalThis.crypto;
    Object.defineProperty(globalThis, "crypto", {
      configurable: true,
      value: {
        getRandomValues: (bytes) => originalCrypto.getRandomValues(bytes),
      },
    });
    try {
      const keys = [harnessIdempotencyKey(), harnessIdempotencyKey()];
      for (const key of keys) {
        expect(key).toMatch(
          /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
        );
      }
      expect(keys[0]).not.toBe(keys[1]);
    } finally {
      Object.defineProperty(globalThis, "crypto", {
        configurable: true,
        value: originalCrypto,
      });
    }
  });
});

describe("builder chat events", () => {
  const job = `/simulate/api/harness-jobs/${JOB_ID}/`;

  it("polls for the ones after a sequence and reads back the ones before", async () => {
    await getHarnessJob(JOB_ID, { eventsAfter: 5 });
    expect(axios.get).toHaveBeenLastCalledWith(job, {
      params: { events_after: 5 },
    });
    await listHarnessChatHistory(JOB_ID, { kind: "events", before: 201 });
    expect(axios.get).toHaveBeenLastCalledWith(`${job}conversation/history/`, {
      params: { kind: "events", before: 201 },
    });
    await listHarnessChatHistory(JOB_ID, { kind: "messages", around: "m1" });
    expect(axios.get).toHaveBeenLastCalledWith(`${job}conversation/history/`, {
      params: { kind: "messages", around: "m1" },
    });
  });
});

describe("sendHarnessConversationMessage", () => {
  beforeEach(() => {
    axios.post.mockClear();
  });

  it("posts the durable message envelope to the contracted endpoint", async () => {
    const payload = {
      content: "Add five payment-failure scenarios",
      client_request_id: "message-1",
      kind: "user_message",
    };
    await sendHarnessConversationMessage(JOB_ID, payload);
    expect(axios.post).toHaveBeenCalledWith(
      `/simulate/api/harness-jobs/${JOB_ID}/conversation/messages/`,
      payload,
    );
  });
});
