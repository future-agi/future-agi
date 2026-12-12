import { beforeEach, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { postAddQueueItems } from "../annotation-queues";

vi.mock("src/utils/axios", () => ({ default: { post: vi.fn() } }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

beforeEach(() => vi.clearAllMocks());

it.each([
  // The scan can advance without filling the page, even without any matches.
  { matched: 0, added: 0, more: true, limited: false, incompleteScan: true },
  { matched: 2, added: 1, more: true, limited: false, incompleteScan: true },
  // Matched IDs count toward the cap even if some cannot be added.
  { matched: 5, added: 3, more: true, limited: true, incompleteScan: false },
  { matched: 6, added: 4, more: true, limited: true, incompleteScan: false },
  { matched: 5, added: 5, more: false, limited: false, incompleteScan: false },
])("reports matched=$matched, has_more=$more without continuing", async ({
  matched, added, more, limited, incompleteScan,
}) => {
  const page = {
    added,
    duplicates: 0,
    total_matching: matched,
    total_matching_is_lower_bound: more,
    has_more: more,
    next_cursor: more ? "signed-checkpoint" : null,
  };
  axios.post.mockResolvedValueOnce({ data: { result: page } });

  const response = await postAddQueueItems({
    queueId: "queue",
    selection: { mode: "filter", source_type: "trace", project_id: "project" },
    maxItems: 5,
  });

  expect(axios.post).toHaveBeenCalledTimes(1);
  expect(response.data.result).toMatchObject({ ...page, limited, incompleteScan });
});
