import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { copyAnnotationQueueItems } from "../duplicate-queue-items";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));

const source = (id) => ({ source_type: "dataset_row", source_id: id });
const pair = (number) => ({
  id: `item-${number}`,
  source_type: "pairwise",
  source_id: null,
  source_a: source(`a-${number}`),
  source_b: source(`b-${number}`),
});

const copy = () =>
  copyAnnotationQueueItems({
    sourceQueueId: "queue-1",
    targetQueueId: "queue-2",
    mode: "pairwise",
  });

describe("copying the pairs of a queue", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockResolvedValue({
      data: { count: 3, results: [pair(1), pair(2), pair(3)] },
    });
  });

  it("still copies the other pairs when one source is gone", async () => {
    // The server refuses a whole request when one of its sources is missing.
    axios.post.mockImplementation(async (_url, { pairs }) => {
      if (pairs.some(({ source_b }) => source_b.source_id === "b-2")) {
        throw { statusCode: 400, result: "Source B is missing." };
      }
      return { data: { result: { added: pairs.length, duplicates: 0 } } };
    });

    await expect(copy()).resolves.toMatchObject({
      totalCopied: 2,
      failedBatches: 1,
    });
  });

  it("does not repeat a request that failed for another reason", async () => {
    axios.post.mockRejectedValue({ statusCode: 503 });

    await expect(copy()).resolves.toMatchObject({
      totalCopied: 0,
      failedBatches: 1,
    });
    expect(axios.post).toHaveBeenCalledOnce();
  });
});
