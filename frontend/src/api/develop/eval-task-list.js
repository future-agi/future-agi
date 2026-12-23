import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// The existing eval tasks a dataset can be attached to (first page).
export const EVAL_TASK_LIST_PAGE_SIZE = 25;

const listUrl = () =>
  endpoints?.project?.getEvalTaskList?.() ||
  "/tracer/eval-task/list_eval_tasks/";

export const evalTaskListQueryKey = () => [
  "eval-tasks",
  "list",
  { page_size: EVAL_TASK_LIST_PAGE_SIZE, source_type: "dataset" },
];

/** The eval task list; `isError` when it couldn't be loaded. */
export function useEvalTaskList({ enabled = true } = {}) {
  return useQuery({
    queryKey: evalTaskListQueryKey(),
    queryFn: async () => {
      const resp = await axios.get(listUrl(), {
        params: {
          page_number: 0,
          page_size: EVAL_TASK_LIST_PAGE_SIZE,
          source_type: "dataset",
        },
      });
      const rows = resp?.data?.result?.table || resp?.data?.results || [];
      return Array.isArray(rows) ? rows : [];
    },
    enabled,
  });
}
