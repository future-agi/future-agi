import { beforeEach, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { postAddQueueItems } from "../annotation-queues";
vi.mock("src/utils/axios", () => ({ default: { post: vi.fn() } }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
beforeEach(() => vi.clearAllMocks());
it("Observe stops at one bounded page even when more matches exist", async () => {
  axios.post.mockResolvedValueOnce({
    data: {
      result: {
        added: 950,
        duplicates: 50,
        has_more: true,
        next_cursor: "next",
      },
    },
  });
  axios.post.mockResolvedValueOnce({
    data: { result: { added: 1000, duplicates: 0, has_more: false } },
  });
  const selection = {
    mode: "filter",
    source_type: "trace",
    project_id: "project",
    filter: [{ column_id: "name" }],
    exclude_ids: ["excluded"],
  };
  const result = await postAddQueueItems({
    queueId: "queue",
    selection,
    maxItems: 1000,
  });
  expect(axios.post).toHaveBeenCalledTimes(1);
  expect(axios.post.mock.calls[0][1]).toEqual({
    selection: { ...selection, max_items: 1000 },
  });
  expect(result.data.result).toMatchObject({
    added: 950,
    duplicates: 50,
    limited: true,
  });
  expect(selection).not.toHaveProperty("max_items");
});
it("manual Observe selections over the cap reject before mutation", async () => {
  await expect(
    postAddQueueItems({
      queueId: "queue",
      items: Array.from({ length: 1001 }, (_, i) => ({
        source_type: "trace",
        source_id: String(i),
      })),
      maxItems: 1000,
    }),
  ).rejects.toThrow(/1,000|1000/);
  expect(axios.post).not.toHaveBeenCalled();
});
