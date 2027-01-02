import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import {
  annotationQueueEndpoints,
  annotationQueueKeys,
  ADD_QUEUE_ITEMS_TIMEOUT_MS,
  queueItemKeys,
  annotateKeys,
  automationRuleKeys,
  extractErrorMessage,
  postAddQueueItems,
  useAddQueueItems,
  useCreateAutomationRule,
  useCreateAnnotationQueue,
  useEvaluateRule,
  useExportToDataset,
  useBulkReviewItems,
  useCreateDiscussionComment,
  useDeleteDiscussionComment,
  useGetOrCreateDefaultQueue,
  useEditableQueueLabels,
  useAddLabelToQueue,
  useRemoveLabelFromQueue,
  useAnnotateDetail,
  useAssignQueueItems,
  useCompleteItem,
  useItemDiscussion,
  useNextItem,
  useOrgMembersInfinite,
  useQueueItems,
  useQueueItemsForSource,
  useSkipItem,
  useReopenDiscussionThread,
  useRestoreAnnotationQueue,
  useReviewItem,
  useResolveDiscussionThread,
  useSubmitAnnotations,
  useToggleDiscussionReaction,
  useUpdateDiscussionComment,
} from "../annotation-queues";
import { useRuleRunProblem } from "../rule-run-problem";
import { INTERACTIVE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";

vi.mock("src/utils/axios", () => ({
  default: {
    delete: vi.fn(),
    get: vi.fn(),
    patch: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
}

function createQueryWrapper(queryClient = createTestQueryClient()) {
  function QueryWrapper({ children }) {
    return React.createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }

  QueryWrapper.propTypes = {
    children: PropTypes.node,
  };

  return QueryWrapper;
}

describe("Annotation Queues API", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  describe("queue endpoints", () => {
    it("has correct list endpoint", () => {
      expect(annotationQueueEndpoints.list).toBe(
        "/model-hub/annotation-queues/",
      );
    });

    it("generates correct detail endpoint", () => {
      expect(annotationQueueEndpoints.detail("q-123")).toBe(
        "/model-hub/annotation-queues/q-123/",
      );
    });

    it("generates correct restore endpoint", () => {
      expect(annotationQueueEndpoints.restore("q-123")).toBe(
        "/model-hub/annotation-queues/q-123/restore/",
      );
    });

    it("generates correct updateStatus endpoint", () => {
      expect(annotationQueueEndpoints.updateStatus("q-123")).toBe(
        "/model-hub/annotation-queues/q-123/update-status/",
      );
    });

    it("generates correct bulk-review and discussion-comment endpoints", () => {
      expect(annotationQueueEndpoints.bulkReviewItems("q-123")).toBe(
        "/model-hub/annotation-queues/q-123/items/bulk-review/",
      );
      expect(
        annotationQueueEndpoints.discussionComment(
          "q-123",
          "item-1",
          "comment-1",
        ),
      ).toBe(
        "/model-hub/annotation-queues/q-123/items/item-1/discussion/comments/comment-1/",
      );
    });
  });

  describe("queue query keys", () => {
    it("has correct all key", () => {
      expect(annotationQueueKeys.all).toEqual(["annotation-queues"]);
    });

    it("generates list key with filters", () => {
      const filters = { status: "active", page: 2 };
      expect(annotationQueueKeys.list(filters)).toEqual([
        "annotation-queues",
        "list",
        filters,
      ]);
    });

    it("generates detail key", () => {
      expect(annotationQueueKeys.detail("q-123")).toEqual([
        "annotation-queues",
        "detail",
        "q-123",
      ]);
    });
  });

  describe("extractErrorMessage", () => {
    it("reads structured entitlement messages from nested backend errors", () => {
      expect(
        extractErrorMessage(
          {
            error: {
              code: "ENTITLEMENT_LIMIT",
              message:
                "You've reached the 10 annotation queues limit across this organization",
              detail: { current_usage: 10, limit: 10 },
            },
          },
          "Failed",
        ),
      ).toBe(
        "You've reached the 10 annotation queues limit across this organization",
      );
    });
  });

  describe("useAddQueueItems", () => {
    it("leaves enumerated adds on their existing transport contract", async () => {
      axios.post.mockResolvedValueOnce({ data: { result: { added: 1 } } });
      const items = [{ source_type: "trace", source_id: "trace-1" }];

      await postAddQueueItems({ queueId: "queue-1", items });

      expect(axios.post).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/add-items/",
        { items },
      );
    });

    it("sends an AbortSignal and the configured transport ceiling", async () => {
      axios.post.mockResolvedValueOnce({ data: { result: { added: 1 } } });

      await postAddQueueItems({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      expect(axios.post).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/add-items/",
        {
          selection: {
            mode: "filter",
            source_type: "trace",
            project_id: "project-1",
          },
        },
        {
          signal: expect.any(AbortSignal),
          timeout: ADD_QUEUE_ITEMS_TIMEOUT_MS,
        },
      );
      expect(ADD_QUEUE_ITEMS_TIMEOUT_MS).toBe(INTERACTIVE_REQUEST_TIMEOUT_MS);
    });

    it("continues filter adds to the terminal page and aggregates counts", async () => {
      axios.post
        .mockResolvedValueOnce({
          data: {
            status: true,
            result: {
              added: 10_000,
              duplicates: 1,
              errors: ["first-page skip"],
              queue_status: "pending",
              total_matching: 10_001,
              total_matching_is_lower_bound: true,
              has_more: true,
              next_cursor: "cursor-1",
              next_cursor_fingerprint: "a".repeat(64),
            },
          },
        })
        .mockResolvedValueOnce({
          data: {
            status: true,
            result: {
              added: 7,
              duplicates: 2,
              errors: [],
              queue_status: "active",
              total_matching: 10_009,
              total_matching_is_lower_bound: true,
              has_more: true,
              next_cursor: "cursor-2",
              next_cursor_fingerprint: "b".repeat(64),
            },
          },
        })
        .mockResolvedValueOnce({
          data: {
            status: true,
            result: {
              added: 3,
              duplicates: 0,
              errors: ["terminal skip"],
              queue_status: "active",
              total_matching: 10_012,
              total_matching_is_lower_bound: false,
              has_more: false,
              next_cursor: null,
              next_cursor_fingerprint: null,
            },
          },
        });
      const selection = {
        mode: "filter",
        source_type: "trace",
        project_id: "project-1",
        filter: [],
        exclude_ids: [],
      };

      const response = await postAddQueueItems({
        queueId: "queue-1",
        selection,
      });

      expect(axios.post).toHaveBeenCalledTimes(3);
      expect(axios.post.mock.calls.map((call) => call[1].selection)).toEqual([
        selection,
        { ...selection, cursor: "cursor-1" },
        { ...selection, cursor: "cursor-2" },
      ]);
      expect(response.data.result).toEqual({
        added: 10_010,
        duplicates: 3,
        errors: ["first-page skip", "terminal skip"],
        error_count: 2,
        queue_status: "active",
        total_matching: 10_012,
        total_matching_is_lower_bound: false,
        has_more: false,
        next_cursor: null,
        next_cursor_fingerprint: null,
      });
    });

    it("keeps the reason from structured filter-add error objects", async () => {
      axios.post.mockResolvedValueOnce({
        data: {
          status: true,
          result: {
            added: 0,
            duplicates: 0,
            errors: [
              {
                source_type: "trace",
                code: "unavailable",
                error:
                  "1 trace is still in progress and was not added to the annotation queue.",
              },
            ],
            queue_status: "active",
            has_more: false,
            next_cursor: null,
            next_cursor_fingerprint: null,
          },
        },
      });

      const response = await postAddQueueItems({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      expect(response.data.result.errors).toEqual([
        "1 trace is still in progress and was not added to the annotation queue.",
      ]);
      expect(response.data.result.error_count).toBe(1);
    });

    it("rejects re-signed cursors for the same continuation boundary", async () => {
      axios.post
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 2,
              duplicates: 0,
              errors: [],
              has_more: true,
              next_cursor: "signed-cursor-first",
              next_cursor_fingerprint: "c".repeat(64),
            },
          },
        })
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 1,
              duplicates: 0,
              errors: [],
              has_more: true,
              next_cursor: "signed-cursor-rotated",
              next_cursor_fingerprint: "c".repeat(64),
            },
          },
        });

      await expect(
        postAddQueueItems({
          queueId: "queue-1",
          selection: {
            mode: "filter",
            source_type: "trace",
            project_id: "project-1",
          },
        }),
      ).rejects.toMatchObject({
        code: "repeated_bulk_continuation",
        partialAddResult: expect.objectContaining({ added: 3 }),
      });
      expect(axios.post).toHaveBeenCalledTimes(2);
    });

    it("rejects a repeated continuation instead of looping", async () => {
      axios.post
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 2,
              duplicates: 0,
              errors: [],
              has_more: true,
              next_cursor: "cursor-1",
            },
          },
        })
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 1,
              duplicates: 1,
              errors: [],
              has_more: true,
              next_cursor: "cursor-1",
            },
          },
        });

      await expect(
        postAddQueueItems({
          queueId: "queue-1",
          selection: {
            mode: "filter",
            source_type: "trace",
            project_id: "project-1",
          },
        }),
      ).rejects.toMatchObject({
        code: "repeated_bulk_continuation",
        partialAddResult: expect.objectContaining({
          added: 3,
          duplicates: 1,
          has_more: true,
        }),
      });
      expect(axios.post).toHaveBeenCalledTimes(2);
    });

    it("rejects a malformed non-terminal cursor before another POST", async () => {
      axios.post.mockResolvedValueOnce({
        data: {
          result: {
            added: 2,
            duplicates: 0,
            errors: [],
            has_more: true,
            next_cursor: "   ",
          },
        },
      });

      await expect(
        postAddQueueItems({
          queueId: "queue-1",
          selection: {
            mode: "filter",
            source_type: "trace",
            project_id: "project-1",
          },
        }),
      ).rejects.toMatchObject({
        code: "invalid_bulk_continuation",
        partialAddResult: expect.objectContaining({ added: 2 }),
      });
      expect(axios.post).toHaveBeenCalledTimes(1);
    });

    it.each([
      {
        label: "cursor token",
        continuation: { next_cursor: "unexpected-cursor" },
      },
      {
        label: "cursor fingerprint",
        continuation: { next_cursor_fingerprint: "d".repeat(64) },
      },
    ])(
      "rejects terminal metadata with a non-null $label",
      async ({ continuation }) => {
        axios.post.mockResolvedValueOnce({
          data: {
            result: {
              added: 2,
              duplicates: 0,
              errors: [],
              has_more: false,
              ...continuation,
            },
          },
        });

        await expect(
          postAddQueueItems({
            queueId: "queue-1",
            selection: {
              mode: "filter",
              source_type: "trace",
              project_id: "project-1",
            },
          }),
        ).rejects.toMatchObject({
          code: "invalid_bulk_continuation",
          partialAddResult: expect.objectContaining({ added: 2 }),
        });
        expect(axios.post).toHaveBeenCalledTimes(1);
      },
    );

    it("accepts a legacy terminal response that omits continuation fields", async () => {
      axios.post.mockResolvedValueOnce({
        data: {
          result: {
            added: 2,
            duplicates: 0,
            errors: [],
            has_more: false,
          },
        },
      });

      const response = await postAddQueueItems({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      expect(response.data.result).toMatchObject({
        added: 2,
        has_more: false,
        next_cursor: null,
        next_cursor_fingerprint: null,
      });
      expect(axios.post).toHaveBeenCalledTimes(1);
    });

    it("bounds aggregate error samples while retaining the exact error count", async () => {
      const longErrors = Array.from(
        { length: 15 },
        (_, index) => `error-${index}-${"x".repeat(700)}`,
      );
      axios.post
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 1,
              duplicates: 0,
              errors: longErrors,
              has_more: true,
              next_cursor: "cursor-1",
            },
          },
        })
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 1,
              duplicates: 0,
              errors: longErrors,
              has_more: false,
              next_cursor: null,
            },
          },
        });

      const response = await postAddQueueItems({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      expect(response.data.result.error_count).toBe(30);
      expect(response.data.result.errors).toHaveLength(20);
      expect(
        response.data.result.errors.every((error) => error.length <= 512),
      ).toBe(true);
    });

    it("does not traverse page errors after the bounded sample is full", async () => {
      const guardedErrors = new Proxy(
        Array.from({ length: 1_000 }, (_, index) => `error-${index}`),
        {
          get(target, property, receiver) {
            const index = Number(property);
            if (Number.isInteger(index) && index >= 20) {
              throw new Error("unbounded error traversal");
            }
            return Reflect.get(target, property, receiver);
          },
        },
      );
      axios.post.mockResolvedValueOnce({
        data: {
          result: {
            added: 0,
            duplicates: 0,
            errors: guardedErrors,
            has_more: false,
            next_cursor: null,
          },
        },
      });

      const response = await postAddQueueItems({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      expect(response.data.result.errors).toHaveLength(20);
      expect(response.data.result.error_count).toBe(1_000);
    });

    it("preserves a mid-chain failure and reports confirmed prior progress", async () => {
      const failure = {
        response: { data: { code: "source_resolve_unavailable" } },
      };
      axios.post
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 4,
              duplicates: 1,
              errors: [],
              has_more: true,
              next_cursor: "cursor-1",
            },
          },
        })
        .mockRejectedValueOnce(failure);

      await expect(
        postAddQueueItems({
          queueId: "queue-1",
          selection: {
            mode: "filter",
            source_type: "trace",
            project_id: "project-1",
          },
        }),
      ).rejects.toBe(failure);
      expect(failure.partialAddResult).toMatchObject({
        added: 4,
        duplicates: 1,
      });
      expect(axios.post).toHaveBeenCalledTimes(2);
    });

    it("invalidates queue caches when a continuation chain partially commits", async () => {
      const failure = {
        response: { data: { code: "source_resolve_unavailable" } },
      };
      axios.post
        .mockResolvedValueOnce({
          data: {
            result: {
              added: 4,
              duplicates: 0,
              errors: [],
              has_more: true,
              next_cursor: "cursor-1",
            },
          },
        })
        .mockRejectedValueOnce(failure);
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
      const { result } = renderHook(() => useAddQueueItems(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(failure.partialAddResult).toMatchObject({ added: 4 });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: queueItemKeys.all("queue-1"),
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: annotationQueueKeys.all,
      });
    });

    it("actively aborts a request at the transport ceiling", async () => {
      vi.useFakeTimers();
      let requestSignal;
      axios.post.mockImplementationOnce((_url, _payload, config) => {
        requestSignal = config.signal;
        return new Promise((_resolve, reject) => {
          requestSignal.addEventListener("abort", () => {
            reject({ transportCode: "ERR_CANCELED" });
          });
        });
      });

      const pending = postAddQueueItems({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });
      const rejected = expect(pending).rejects.toMatchObject({
        transportCode: "ERR_CANCELED",
      });

      await vi.advanceTimersByTimeAsync(ADD_QUEUE_ITEMS_TIMEOUT_MS);
      await rejected;
      expect(requestSignal.aborted).toBe(true);
    });

    it("shows an unknown-outcome warning instead of claiming rollback on abort", async () => {
      axios.post.mockRejectedValueOnce({ transportCode: "ERR_CANCELED" });
      const { result } = renderHook(() => useAddQueueItems(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "We couldn't confirm whether the items were added. Refresh the queue and check before retrying.",
          { variant: "error" },
        );
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    });

    it("uses the same unknown-outcome warning for a network failure", async () => {
      axios.post.mockRejectedValueOnce({ transportCode: "ERR_NETWORK" });
      const { result } = renderHook(() => useAddQueueItems(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "We couldn't confirm whether the items were added. Refresh the queue and check before retrying.",
          { variant: "error" },
        );
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    });

    it("claims no additions only for the backend rollback deadline code", async () => {
      axios.post.mockRejectedValueOnce({
        code: "add_items_deadline_exceeded",
      });
      const { result } = renderHook(() => useAddQueueItems(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        selection: {
          mode: "filter",
          source_type: "trace",
          project_id: "project-1",
        },
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Adding matching items took too long. Nothing was added. Please retry.",
          { variant: "error" },
        );
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    });
  });

  describe("useCreateAnnotationQueue", () => {
    it("surfaces structured queue limit messages in the snackbar", async () => {
      axios.post.mockRejectedValueOnce({
        error: {
          code: "ENTITLEMENT_LIMIT",
          message:
            "You've reached the 10 annotation queues limit across this organization",
          detail: { current_usage: 10, limit: 10 },
        },
      });

      const { result } = renderHook(() => useCreateAnnotationQueue(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({ name: "Limit blocked queue" });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "You've reached the 10 annotation queues limit across this organization",
          { variant: "error" },
        );
      });
    });
  });

  describe("useGetOrCreateDefaultQueue", () => {
    it("surfaces the backend org-wide queue limit message in the snackbar", async () => {
      const backendMessage =
        "You've reached the 3 annotation queues limit across this organization (5 existing queues; 2 in the current workspace and 3 in other workspaces). Archive unused queues in another workspace or upgrade your plan.";

      axios.post.mockRejectedValueOnce({
        error: {
          code: "ENTITLEMENT_LIMIT",
          message: backendMessage,
          detail: {
            current_usage: 5,
            limit: 3,
            workspace_usage: 2,
            other_workspace_usage: 3,
          },
        },
      });

      const { result } = renderHook(() => useGetOrCreateDefaultQueue(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({ projectId: "project-1" });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(backendMessage, {
          variant: "error",
        });
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(axios.post).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/get-or-create-default/",
        { project_id: "project-1" },
      );
    });

    it("lets an inline caller own the exact entitlement error without any toast", async () => {
      const backendMessage =
        "You've reached the 10 annotation queues limit across this organization.";
      axios.post.mockRejectedValueOnce({
        error: { code: "ENTITLEMENT_LIMIT", message: backendMessage },
      });

      const queryClient = createTestQueryClient();
      const { result } = renderHook(
        () => useGetOrCreateDefaultQueue({ notifyOnError: false }),
        { wrapper: createQueryWrapper(queryClient) },
      );

      result.current.mutate({ projectId: "project-1" });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      const mutation = queryClient.getMutationCache().getAll().at(-1);
      expect(mutation?.options.meta).toEqual({ errorHandled: true });
    });
  });

  describe("default queue label mutations", () => {
    const infrastructureError = {
      response: {
        status: 503,
        data: {
          detail:
            "Code: 159. DB::Exception: Timeout exceeded\nStack trace: SELECT secret FROM spans",
        },
      },
    };

    it.each(["add", "remove"])(
      "keeps a successful %s in the editable labels when the refresh fails",
      async (action) => {
        const client = createTestQueryClient();
        const queueId = "queue-1";
        const other = { id: "other", name: "Off-page label" };
        const label = { id: "label-1", name: "Review" };
        const adding = action === "add";
        client.setQueryData(
          annotationQueueKeys.editableLabels(queueId),
          adding ? [other] : [other, label],
        );
        axios.post.mockResolvedValueOnce({
          data: { result: adding ? { label } : { removed: true } },
        });
        axios.get.mockRejectedValueOnce(new Error("Queue detail unavailable"));
        const { result } = renderHook(
          () => ({
            labels: useEditableQueueLabels(queueId),
            add: useAddLabelToQueue(),
            remove: useRemoveLabelFromQueue(),
          }),
          { wrapper: createQueryWrapper(client) },
        );

        result.current[action].mutate({ queueId, labelId: label.id });
        await waitFor(() =>
          expect(result.current[action].isSuccess).toBe(true),
        );
        expect(result.current.labels.isRefetchError).toBe(true);
        expect(result.current.labels.data).toEqual(
          adding ? [other, label] : [other],
        );
      },
    );

    it("sanitizes add-label failures and owns the global error policy", async () => {
      axios.post.mockRejectedValueOnce(infrastructureError);
      const queryClient = createTestQueryClient();
      const { result } = renderHook(() => useAddLabelToQueue(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({ queueId: "queue-1", labelId: "label-1" });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to add label to queue",
        { variant: "error" },
      );
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(
        queryClient.getMutationCache().getAll().at(-1)?.options.meta,
      ).toEqual({ errorHandled: true });
    });

    it("sanitizes remove-label failures and owns the global error policy", async () => {
      axios.post.mockRejectedValueOnce(infrastructureError);
      const queryClient = createTestQueryClient();
      const { result } = renderHook(() => useRemoveLabelFromQueue(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({ queueId: "queue-1", labelId: "label-1" });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to remove label from queue",
        { variant: "error" },
      );
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(
        queryClient.getMutationCache().getAll().at(-1)?.options.meta,
      ).toEqual({ errorHandled: true });
    });
  });

  describe("useRestoreAnnotationQueue", () => {
    it.each(["normalized", "axios"])(
      "shows the actionable restore-name conflict for %s errors",
      async (shape) => {
        const message =
          "An active queue already uses this name in the same scope. Rename the active queue using Edit, then return to Archived and restore this queue.";
        const payload = {
          code: "queue_name_conflict",
          message,
          result: message,
        };
        axios.post.mockRejectedValueOnce(
          shape === "axios"
            ? { response: { status: 409, data: payload } }
            : { ...payload, statusCode: 409 },
        );
        const queryClient = createTestQueryClient();
        const invalidateQueries = vi.spyOn(queryClient, "invalidateQueries");
        const { result } = renderHook(() => useRestoreAnnotationQueue(), {
          wrapper: createQueryWrapper(queryClient),
        });

        result.current.mutate("archived-review");

        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(enqueueSnackbar).toHaveBeenCalledWith(message, {
          variant: "error",
        });
        expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
        expect(invalidateQueries).not.toHaveBeenCalled();
        expect(
          queryClient.getMutationCache().getAll().at(-1)?.options.meta,
        ).toEqual({ errorHandled: true });
      },
    );

    it("keeps unexpected restore errors generic", async () => {
      axios.post.mockRejectedValueOnce({
        statusCode: 500,
        result: "private database diagnostic",
      });
      const { result } = renderHook(() => useRestoreAnnotationQueue(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate("archived-review");

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to restore queue", {
        variant: "error",
      });
    });

    it("posts an explicit empty body so the backend accepts the restore", async () => {
      axios.post.mockResolvedValueOnce({ data: { status: true } });

      const { result } = renderHook(() => useRestoreAnnotationQueue(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate("queue-1");

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          annotationQueueEndpoints.restore("queue-1"),
          {},
        );
      });
    });
  });

  describe("queue item keys", () => {
    it("generates all key for queue", () => {
      expect(queueItemKeys.all("q-1")).toEqual(["queue-items", "q-1"]);
    });

    it("generates list key with filters", () => {
      const filters = { status: "pending" };
      expect(queueItemKeys.list("q-1", filters)).toEqual([
        "queue-items",
        "q-1",
        "list",
        filters,
      ]);
    });
  });

  describe("useQueueItems", () => {
    it("serializes multi-select filters as repeated query params", async () => {
      axios.get.mockResolvedValueOnce({
        data: { results: [], count: 0, current_page: 1, total_pages: 1 },
      });

      renderHook(
        () =>
          useQueueItems("q-1", {
            status: ["pending", "completed"],
            source_type: ["dataset_row", "trace"],
          }),
        { wrapper: createQueryWrapper() },
      );

      await waitFor(() => expect(axios.get).toHaveBeenCalled());

      const requestConfig = axios.get.mock.calls[0][1];
      expect(
        requestConfig.paramsSerializer.serialize(requestConfig.params),
      ).toBe(
        "status=pending&status=completed&source_type=dataset_row&source_type=trace&page=1&limit=25",
      );
    });
  });

  describe("annotate keys", () => {
    it("generates detail key", () => {
      expect(annotateKeys.detail("q-1", "item-1")).toEqual([
        "annotate-detail",
        "q-1",
        "item-1",
      ]);
    });

    it("generates annotator-scoped detail key", () => {
      expect(annotateKeys.detail("q-1", "item-1", "user-1")).toEqual([
        "annotate-detail",
        "q-1",
        "item-1",
        "user-1",
      ]);
    });

    it("generates filtered detail key", () => {
      expect(
        annotateKeys.detail("q-1", "item-1", undefined, {
          include_completed: true,
        }),
      ).toEqual([
        "annotate-detail",
        "q-1",
        "item-1",
        { include_completed: true },
      ]);
    });

    it("generates nextItem key", () => {
      expect(annotateKeys.nextItem("q-1")).toEqual([
        "annotate-next-item",
        "q-1",
      ]);
    });

    it("generates filtered nextItem key", () => {
      expect(
        annotateKeys.nextItem("q-1", { review_status: "pending_review" }),
      ).toEqual([
        "annotate-next-item",
        "q-1",
        { review_status: "pending_review" },
      ]);
    });

    it("generates annotations key", () => {
      expect(annotateKeys.annotations("q-1", "item-1")).toEqual([
        "item-annotations",
        "q-1",
        "item-1",
      ]);
    });

    it("generates discussion key", () => {
      expect(annotateKeys.discussion("q-1", "item-1")).toEqual([
        "annotate-discussion",
        "q-1",
        "item-1",
      ]);
    });
  });

  describe("automation rule keys", () => {
    it("generates all key for queue", () => {
      expect(automationRuleKeys.all("q-1")).toEqual([
        "automation-rules",
        "q-1",
      ]);
    });

    it("generates list key for queue", () => {
      expect(automationRuleKeys.list("q-1")).toEqual([
        "automation-rules",
        "q-1",
        "list",
      ]);
    });
  });

  describe("useAnnotateDetail", () => {
    it("passes annotator_id when an annotator is selected", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { annotations: [] } },
      });

      const { result } = renderHook(
        () =>
          useAnnotateDetail("queue-1", "item-1", {
            annotatorId: "user-2",
          }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/item-1/annotate-detail/",
        { params: { annotator_id: "user-2" } },
      );
    });

    it("passes include_completed when completed items are visible", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { annotations: [] } },
      });

      const { result } = renderHook(
        () =>
          useAnnotateDetail("queue-1", "item-1", {
            includeCompleted: true,
          }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/item-1/annotate-detail/",
        { params: { include_completed: true } },
      );
    });

    it("does not add completed navigation params unless the UI explicitly opts in", async () => {
      axios.get.mockResolvedValueOnce({
        data: {
          result: {
            item: { id: "item-1", status: "completed" },
            next_item_id: "item-2",
          },
        },
      });

      const { result } = renderHook(
        () => useAnnotateDetail("queue-1", "item-1"),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/item-1/annotate-detail/",
        undefined,
      );
      expect(result.current.data.next_item_id).toBe("item-2");
    });

    it("passes review view mode without requiring a pending-review filter", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { annotations: [] } },
      });

      const { result } = renderHook(
        () =>
          useAnnotateDetail("queue-1", "item-1", {
            viewMode: "review",
          }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/item-1/annotate-detail/",
        { params: { view_mode: "review" } },
      );
    });

    it("passes review mode, selected annotator, and review status together", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { annotations: [] } },
      });

      const { result } = renderHook(
        () =>
          useAnnotateDetail("queue-1", "item-1", {
            viewMode: "review",
            reviewStatus: "pending_review",
            annotatorId: "user-2",
          }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/item-1/annotate-detail/",
        {
          params: {
            annotator_id: "user-2",
            view_mode: "review",
            review_status: "pending_review",
          },
        },
      );
    });
  });

  describe("useNextItem", () => {
    it("refetches on mount instead of trusting cached next item data", async () => {
      const queryClient = createTestQueryClient();
      queryClient.setQueryData(annotateKeys.nextItem("queue-1"), {
        data: { result: { item: { id: "old-item" } } },
      });
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "new-item" } } },
      });

      const { result } = renderHook(() => useNextItem("queue-1"), {
        wrapper: createQueryWrapper(queryClient),
      });

      expect(result.current.data).toEqual({ id: "old-item" });

      await waitFor(() => {
        expect(axios.get).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/next-item/",
          undefined,
        );
      });
      await waitFor(() => {
        expect(result.current.data).toEqual({ id: "new-item" });
      });
    });

    it("passes review mode filters", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "item-1" } } },
      });

      const { result } = renderHook(
        () => useNextItem("queue-1", { reviewStatus: "pending_review" }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/next-item/",
        { params: { review_status: "pending_review" } },
      );
    });

    it("passes annotator mode filters", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "item-1" } } },
      });

      const { result } = renderHook(
        () => useNextItem("queue-1", { excludeReviewStatus: "pending_review" }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/next-item/",
        { params: { exclude_review_status: "pending_review" } },
      );
    });

    it("passes include_completed when completed items are visible", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "item-1" } } },
      });

      const { result } = renderHook(
        () => useNextItem("queue-1", { includeCompleted: true }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/next-item/",
        { params: { include_completed: true } },
      );
    });

    it("leaves completed queue default navigation to the backend", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "item-1", status: "completed" } } },
      });

      const { result } = renderHook(() => useNextItem("queue-1"), {
        wrapper: createQueryWrapper(),
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/next-item/",
        undefined,
      );
      expect(result.current.data).toEqual({
        id: "item-1",
        status: "completed",
      });
    });

    it("passes review view mode for manager submission browsing", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "item-1" } } },
      });

      const { result } = renderHook(
        () =>
          useNextItem("queue-1", {
            viewMode: "review",
            includeCompleted: true,
          }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/next-item/",
        { params: { view_mode: "review", include_completed: true } },
      );
    });

    it("passes review status with review view mode for review queues", async () => {
      axios.get.mockResolvedValueOnce({
        data: { result: { item: { id: "item-1" } } },
      });

      const { result } = renderHook(
        () =>
          useNextItem("queue-1", {
            viewMode: "review",
            reviewStatus: "pending_review",
          }),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/next-item/",
        { params: { view_mode: "review", review_status: "pending_review" } },
      );
    });
  });

  describe("useQueueItemsForSource", () => {
    it("passes span_notes_source_id for trace call annotation notes", async () => {
      axios.get.mockResolvedValueOnce({ data: { result: [] } });

      const { result } = renderHook(
        () =>
          useQueueItemsForSource([
            {
              sourceType: "trace",
              sourceId: "trace-1",
              spanNotesSourceId: "span-1",
            },
          ]),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/for-source/",
        {
          params: {
            sources: JSON.stringify([
              {
                source_type: "trace",
                source_id: "trace-1",
                span_notes_source_id: "span-1",
              },
            ]),
          },
          timeout: 15000,
        },
      );
    });
  });

  describe("useQueueItemsForSource project pin", () => {
    it("lists only the drawer project's queue items", async () => {
      axios.get.mockResolvedValueOnce({ data: { result: [] } });

      const { result } = renderHook(
        () =>
          useQueueItemsForSource(
            [
              { sourceType: "trace", sourceId: "trace-1" },
              { sourceType: "observation_span", sourceId: "span-1" },
            ],
            { projectId: "project-1" },
          ),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/for-source/",
        {
          params: {
            sources: JSON.stringify([
              { source_type: "trace", source_id: "trace-1" },
              { source_type: "observation_span", source_id: "span-1" },
            ]),
            project_id: "project-1",
          },
          timeout: 15000,
        },
      );
    });
  });

  describe("useSubmitAnnotations", () => {
    it("invalidates item annotation history after submit", async () => {
      axios.post.mockResolvedValueOnce({ data: { result: { submitted: 3 } } });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      const { result } = renderHook(() => useSubmitAnnotations(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        annotations: [{ label_id: "label-1", value: 45 }],
        notes: "checked",
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/annotations/submit/",
          {
            annotations: [{ label_id: "label-1", value: 45 }],
            notes: "checked",
          },
        );
      });

      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.detail("queue-1", "item-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.annotations("queue-1", "item-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: queueItemKeys.all("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotationQueueKeys.progress("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotationQueueKeys.all,
        });
      });
    });
  });

  describe("useAssignQueueItems", () => {
    it("optimistically updates annotate detail assignees before the request returns", async () => {
      let resolveRequest;
      axios.post.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRequest = resolve;
          }),
      );
      const queryClient = createTestQueryClient();
      queryClient.setQueryData(annotateKeys.detail("queue-1", "item-1"), {
        data: {
          result: {
            item: { id: "item-1", assigned_users: [] },
          },
        },
      });

      const { result } = renderHook(() => useAssignQueueItems(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemIds: ["item-1"],
        userIds: ["user-1"],
        action: "add",
        assignees: [
          {
            user_id: "user-1",
            name: "Kartik",
            email: "alex.tester@example.com",
          },
        ],
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/assign/",
          {
            item_ids: ["item-1"],
            user_ids: ["user-1"],
            action: "add",
          },
        );
        expect(
          queryClient.getQueryData(annotateKeys.detail("queue-1", "item-1"))
            .data.result.item.assigned_users,
        ).toEqual([
          {
            id: "user-1",
            name: "Kartik",
            email: "alex.tester@example.com",
          },
        ]);
      });

      resolveRequest({ data: { result: {} } });
      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
    });

    it("keeps existing assignee display data when reassignment only sends user IDs", async () => {
      axios.post.mockResolvedValueOnce({ data: { result: {} } });
      const queryClient = createTestQueryClient();
      queryClient.setQueryData(annotateKeys.detail("queue-1", "item-1"), {
        data: {
          result: {
            item: {
              id: "item-1",
              assigned_users: [
                {
                  id: "user-2",
                  name: "Nikhil",
                  email: "nikhil@example.com",
                },
              ],
            },
          },
        },
      });

      const { result } = renderHook(() => useAssignQueueItems(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemIds: ["item-1"],
        userIds: ["user-2"],
        action: "set",
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/assign/",
          {
            item_ids: ["item-1"],
            user_ids: ["user-2"],
            action: "set",
          },
        );
        expect(
          queryClient.getQueryData(annotateKeys.detail("queue-1", "item-1"))
            .data.result.item.assigned_users,
        ).toEqual([
          {
            id: "user-2",
            name: "Nikhil",
            email: "nikhil@example.com",
          },
        ]);
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
    });

    it("rolls back optimistic assignees when assignment fails", async () => {
      axios.post.mockRejectedValueOnce(new Error("failed"));
      const queryClient = createTestQueryClient();
      queryClient.setQueryData(annotateKeys.detail("queue-1", "item-1"), {
        data: {
          result: {
            item: {
              id: "item-1",
              assigned_users: [{ id: "user-2", name: "Nikhil" }],
            },
          },
        },
      });

      const { result } = renderHook(() => useAssignQueueItems(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemIds: ["item-1"],
        userIds: ["user-1"],
        action: "set",
        assignees: [{ user_id: "user-1", name: "Kartik" }],
      });

      await waitFor(() => {
        expect(result.current.isError).toBe(true);
      });
      expect(
        queryClient.getQueryData(annotateKeys.detail("queue-1", "item-1")).data
          .result.item.assigned_users,
      ).toEqual([{ id: "user-2", name: "Nikhil" }]);
    });

    it("surfaces the backend's specific message as the sole error toast", async () => {
      // Regression: the old onError showed a hardcoded "Failed to assign items"
      // beside the global handler's specific message, so two toasts stacked. The
      // mutation now sets meta.errorHandled (global handler stays out) and its
      // onError surfaces the backend's specific message as the single toast.
      enqueueSnackbar.mockClear();
      axios.post.mockRejectedValueOnce({
        result: "Only queue managers can manage queue item assignments.",
        statusCode: 403,
      });

      const { result } = renderHook(() => useAssignQueueItems(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemIds: ["item-1"],
        userIds: ["user-1"],
        action: "set",
      });

      await waitFor(() => {
        expect(result.current.isError).toBe(true);
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Only queue managers can manage queue item assignments.",
        { variant: "error" },
      );
    });
  });

  describe("useCompleteItem", () => {
    it("sends annotator-mode next-item filter when completing", async () => {
      axios.post.mockResolvedValueOnce({
        data: { result: { next_item: null } },
      });

      const { result } = renderHook(() => useCompleteItem(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        exclude: ["item-1"],
        excludeReviewStatus: "pending_review",
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/complete/",
          {
            exclude: ["item-1"],
            exclude_review_status: "pending_review",
          },
        );
      });
    });

    it("sends include_completed when completing from all-items mode", async () => {
      axios.post.mockResolvedValueOnce({
        data: { result: { next_item: null } },
      });

      const { result } = renderHook(() => useCompleteItem(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        includeCompleted: true,
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/complete/",
          { include_completed: true },
        );
      });
    });

    it("invalidates annotate detail and annotation history after complete", async () => {
      axios.post.mockResolvedValueOnce({
        data: { result: { next_item: null } },
      });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      const { result } = renderHook(() => useCompleteItem(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
      });

      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.detail("queue-1", "item-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.annotations("queue-1", "item-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: queueItemKeys.all("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotationQueueKeys.progress("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotationQueueKeys.all,
        });
      });
    });
  });

  describe("useSkipItem", () => {
    it("sends include_completed when skipping from all-items mode", async () => {
      axios.post.mockResolvedValueOnce({
        data: { result: { next_item: null } },
      });

      const { result } = renderHook(() => useSkipItem(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        exclude: ["item-1"],
        includeCompleted: true,
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/skip/",
          { exclude: ["item-1"], include_completed: true },
        );
      });
    });
  });

  describe("useReviewItem", () => {
    it("posts overall and label-level reviewer feedback", async () => {
      axios.post.mockResolvedValueOnce({ data: { result: {} } });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      const { result } = renderHook(() => useReviewItem(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        action: "request_changes",
        notes: "overall feedback",
        labelComments: [
          {
            label_id: "label-1",
            target_annotator_id: "user-1",
            comment: "fix this label",
          },
        ],
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/review/",
          {
            action: "request_changes",
            notes: "overall feedback",
            label_comments: [
              {
                label_id: "label-1",
                target_annotator_id: "user-1",
                comment: "fix this label",
              },
            ],
          },
        );
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith("Changes requested", {
          variant: "warning",
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.detail("queue-1", "item-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.annotations("queue-1", "item-1"),
        });
      });
    });
  });

  describe("useBulkReviewItems", () => {
    it("posts selected item ids and invalidates review-related queries", async () => {
      axios.post.mockResolvedValueOnce({
        data: { result: { reviewed: 2, errors: [] } },
      });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      const { result } = renderHook(() => useBulkReviewItems(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemIds: ["item-1", "item-2"],
        action: "approve",
        notes: "Looks good.",
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/bulk-review/",
          {
            item_ids: ["item-1", "item-2"],
            action: "approve",
            notes: "Looks good.",
          },
        );
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith("2 items reviewed", {
          variant: "success",
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: queueItemKeys.all("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.nextItem("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotationQueueKeys.progress("queue-1"),
        });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotationQueueKeys.analytics("queue-1"),
        });
      });
    });

    it("warns when the backend skips some selected items", async () => {
      axios.post.mockResolvedValueOnce({
        data: { result: { reviewed: 1, errors: [{ item_id: "item-2" }] } },
      });

      const { result } = renderHook(() => useBulkReviewItems(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemIds: ["item-1", "item-2"],
        action: "approve",
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "1 items reviewed, 1 skipped",
          { variant: "warning" },
        );
      });
    });
  });

  describe("useOrgMembersInfinite", () => {
    it("refetches on mount so newly added members are available in queue settings", async () => {
      const queryClient = createTestQueryClient();
      queryClient.setQueryData(["org-members-infinite", "org-1", ""], {
        pages: [
          {
            data: {
              results: [
                {
                  id: "old-user",
                  name: "Old cached member",
                  email: "old@example.com",
                },
              ],
              current_page: 1,
              total_pages: 1,
            },
          },
        ],
        pageParams: [1],
      });
      axios.get.mockResolvedValueOnce({
        data: {
          results: [
            {
              id: "new-user",
              name: "New member",
              email: "new@example.com",
            },
          ],
          current_page: 1,
          total_pages: 1,
        },
      });

      const { result } = renderHook(() => useOrgMembersInfinite("org-1"), {
        wrapper: createQueryWrapper(queryClient),
      });

      expect(result.current.data).toEqual([
        {
          id: "old-user",
          name: "Old cached member",
          email: "old@example.com",
        },
      ]);

      await waitFor(() => {
        expect(axios.get).toHaveBeenCalledWith(
          "/model-hub/organizations/org-1/users/",
          { params: { page: 1, limit: 30 } },
        );
      });
      await waitFor(() => {
        expect(result.current.data).toEqual([
          {
            id: "new-user",
            name: "New member",
            email: "new@example.com",
          },
        ]);
      });
    });
  });

  describe("discussion hooks", () => {
    it("fetches discussion comments and threads for live collaboration", async () => {
      axios.get.mockResolvedValueOnce({
        data: {
          result: {
            review_comments: [{ id: "comment-1" }],
            review_threads: [{ id: "thread-1" }],
          },
        },
      });

      const { result } = renderHook(
        () => useItemDiscussion("queue-1", "item-1"),
        {
          wrapper: createQueryWrapper(),
        },
      );

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });

      expect(axios.get).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/items/item-1/discussion/",
      );
      expect(result.current.data).toEqual({
        review_comments: [{ id: "comment-1" }],
        review_threads: [{ id: "thread-1" }],
      });
    });

    it("posts root comments, scoped replies, and mentions", async () => {
      axios.post.mockResolvedValueOnce({ data: { result: {} } });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
      const { result } = renderHook(() => useCreateDiscussionComment(), {
        wrapper: createQueryWrapper(queryClient),
      });

      result.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        threadId: "thread-1",
        labelId: "label-1",
        comment: "@Narda please check",
        mentionedUserIds: ["user-2"],
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/discussion/",
          {
            comment: "@Narda please check",
            thread_id: "thread-1",
            label_id: "label-1",
            mentioned_user_ids: ["user-2"],
          },
        );
      });
      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.discussion("queue-1", "item-1"),
        });
      });
      expect(invalidateSpy).toHaveBeenCalledTimes(1);
      expect(invalidateSpy).not.toHaveBeenCalledWith({
        queryKey: annotateKeys.detail("queue-1", "item-1"),
      });
      expect(invalidateSpy).not.toHaveBeenCalledWith({
        queryKey: annotateKeys.annotations("queue-1", "item-1"),
      });
    });

    it("posts resolve, reopen, and reaction actions", async () => {
      axios.post.mockResolvedValue({ data: { result: {} } });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      const { result: resolveResult } = renderHook(
        () => useResolveDiscussionThread(),
        { wrapper: createQueryWrapper(queryClient) },
      );
      resolveResult.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        threadId: "thread-1",
      });

      const { result: reopenResult } = renderHook(
        () => useReopenDiscussionThread(),
        { wrapper: createQueryWrapper(queryClient) },
      );
      reopenResult.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        threadId: "thread-1",
      });

      const { result: reactionResult } = renderHook(
        () => useToggleDiscussionReaction(),
        { wrapper: createQueryWrapper(queryClient) },
      );
      reactionResult.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        commentId: "comment-1",
        emoji: "👍",
      });

      await waitFor(() => {
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/discussion/thread-1/resolve/",
          {},
        );
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/discussion/thread-1/reopen/",
          {},
        );
        expect(axios.post).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/discussion/comments/comment-1/reaction/",
          { emoji: "👍" },
        );
      });
      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledTimes(3);
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: annotateKeys.discussion("queue-1", "item-1"),
      });
      expect(invalidateSpy).not.toHaveBeenCalledWith({
        queryKey: annotateKeys.detail("queue-1", "item-1"),
      });
      expect(invalidateSpy).not.toHaveBeenCalledWith({
        queryKey: annotateKeys.annotations("queue-1", "item-1"),
      });
    });

    it("patches and deletes author comments through the discussion comment endpoint", async () => {
      axios.patch.mockResolvedValueOnce({ data: { result: {} } });
      axios.delete.mockResolvedValueOnce({ data: { result: {} } });
      const queryClient = createTestQueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      const { result: updateResult } = renderHook(
        () => useUpdateDiscussionComment(),
        { wrapper: createQueryWrapper(queryClient) },
      );
      updateResult.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        commentId: "comment-1",
        comment: "Updated",
        mentionedUserIds: ["user-2"],
      });

      const { result: deleteResult } = renderHook(
        () => useDeleteDiscussionComment(),
        { wrapper: createQueryWrapper(queryClient) },
      );
      deleteResult.current.mutate({
        queueId: "queue-1",
        itemId: "item-1",
        commentId: "comment-1",
      });

      await waitFor(() => {
        expect(axios.patch).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/discussion/comments/comment-1/",
          {
            comment: "Updated",
            mentioned_user_ids: ["user-2"],
          },
        );
        expect(axios.delete).toHaveBeenCalledWith(
          "/model-hub/annotation-queues/queue-1/items/item-1/discussion/comments/comment-1/",
        );
      });

      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: annotateKeys.discussion("queue-1", "item-1"),
        });
      });
    });
  });

  describe("useCreateAutomationRule", () => {
    it("surfaces backend automation_rules entitlement reasons in the snackbar", async () => {
      axios.post.mockRejectedValueOnce({
        response: {
          status: 403,
          data: {
            status: false,
            result: "automation_rules limit reached for this workspace",
          },
        },
      });

      const { result } = renderHook(() => useCreateAutomationRule(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({
        queueId: "queue-1",
        name: "Quota blocked rule",
        source_type: "trace",
        conditions: {},
        enabled: true,
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "automation_rules limit reached for this workspace",
          { variant: "error" },
        );
      });
    });
  });

  describe("useEvaluateRule", () => {
    it("surfaces flattened 409 duplicate-run errors as warning", async () => {
      axios.post.mockRejectedValueOnce({
        statusCode: 409,
        result: "A run is already in progress for this rule.",
      });

      const { result } = renderHook(() => useEvaluateRule(), {
        wrapper: createQueryWrapper(),
      });

      result.current.mutate({ queueId: "queue-1", ruleId: "rule-1" });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "A run is already in progress for this rule.",
          { variant: "warning" },
        );
      });
    });

    it("shows the backend's exact all-or-nothing ceiling message", async () => {
      const message =
        "Automation rules support at most 10,000 matching items per run. This rule matched more than 10,000 items, so nothing was added.";
      axios.post.mockRejectedValueOnce({
        response: { status: 400, data: { result: message } },
      });

      const queryClient = createTestQueryClient();
      const { result } = renderHook(() => useEvaluateRule(), {
        wrapper: createQueryWrapper(queryClient),
      });
      result.current.mutate({ queueId: "queue-1", ruleId: "rule-1" });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(message, {
          variant: "error",
        });
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      const mutation = queryClient.getMutationCache().getAll().at(-1);
      expect(mutation?.options.meta).toEqual({ errorHandled: true });
    });

    it("warns when a queue's webhook rule could not deliver", async () => {
      // AutomationRuleViewSet.evaluate wraps the counts in `result`.
      axios.post.mockResolvedValueOnce({
        status: 200,
        data: {
          status: true,
          result: {
            matched: 60,
            sampled: 60,
            added: 0,
            duplicates: 0,
            failed: 2,
            deferred: 58,
          },
        },
      });

      const { result } = renderHook(() => useEvaluateRule(), {
        wrapper: createQueryWrapper(),
      });
      result.current.mutate({
        queueId: "queue-1",
        ruleId: "rule-1",
        rule: {
          destination: "webhook",
          queue: "queue-1",
          action_config: { include_io: false, rate_limit_per_hour: 2 },
        },
      });

      await waitFor(() => {
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Rule evaluated: 0 items added, 0 duplicates skipped. 2 deliveries failed. Check that the webhook address answers; the next run tries again. 58 items wait for a later run: the limit of 2 deliveries an hour is reached.",
          { variant: "warning", autoHideDuration: 8000 },
        );
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    });

    it("drops an earlier run's warning when a worker takes the next run", async () => {
      const { result } = renderHook(
        () => ({
          run: useEvaluateRule(),
          problem: useRuleRunProblem("rule-1"),
        }),
        { wrapper: createQueryWrapper() },
      );
      const variables = {
        queueId: "queue-1",
        ruleId: "rule-1",
        rule: { destination: "webhook", queue: "queue-1" },
      };

      axios.post.mockResolvedValueOnce({
        status: 200,
        data: {
          status: true,
          result: { matched: 60, added: 0, failed: 2, deferred: 58 },
        },
      });
      result.current.run.mutate(variables);
      await waitFor(() => {
        expect(result.current.problem?.short).toBe(
          "2 deliveries failed, 58 waiting",
        );
      });

      // AutomationRuleViewSet.evaluate answers a large run without counts.
      axios.post.mockResolvedValueOnce({
        status: 202,
        data: {
          status: "scheduled",
          workflow_id: "automation-rule-eval-rule-1",
          message: "Run scheduled.",
        },
      });
      result.current.run.mutate(variables);
      await waitFor(() => {
        expect(result.current.problem).toBeNull();
      });
      expect(enqueueSnackbar).toHaveBeenLastCalledWith("Run scheduled.", {
        variant: "info",
        autoHideDuration: 6000,
      });
    });

    const seedDatasetCaches = (queryClient) => {
      const keys = {
        rows: ["dataset-detail", "dataset-1", 0, [], [], ""],
        summary: ["evals-summary", "dataset-1", [], [], null],
        details: ["datasets", "details", "org", "ws", "dataset-1"],
        developList: ["develop", "dataset-list"],
        otherRows: ["dataset-detail", "other-dataset", 0],
      };
      Object.values(keys).forEach((queryKey) =>
        queryClient.setQueryData(queryKey, { seeded: true }),
      );
      return keys;
    };
    const datasetRule = {
      destination: "dataset",
      dataset: "dataset-1",
      queue: "queue-1",
    };

    it("invalidates dataset destination rows and summaries after an inline queue-tab run", async () => {
      const queryClient = createTestQueryClient();
      const keys = seedDatasetCaches(queryClient);
      axios.post.mockResolvedValueOnce({
        status: 200,
        data: { result: { added: 1, duplicates: 0 } },
      });

      const { result } = renderHook(() => useEvaluateRule(), {
        wrapper: createQueryWrapper(queryClient),
      });
      result.current.mutate({
        queueId: "queue-1",
        ruleId: "rule-1",
        rule: datasetRule,
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
      [keys.rows, keys.summary, keys.details, keys.developList].forEach(
        (queryKey) => {
          expect(queryClient.getQueryState(queryKey)?.isInvalidated).toBe(true);
        },
      );
      expect(queryClient.getQueryState(keys.otherRows)?.isInvalidated).toBe(
        false,
      );
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Rule evaluated: 1 items added, 0 duplicates skipped",
        { variant: "success" },
      );
      expect(axios.post).toHaveBeenLastCalledWith(
        annotationQueueEndpoints.automationRuleEvaluate("queue-1", "rule-1"),
        {},
      );
    });

    it("does not invalidate dataset rows when the run is handed to a worker", async () => {
      const queryClient = createTestQueryClient();
      const keys = seedDatasetCaches(queryClient);
      axios.post.mockResolvedValueOnce({
        status: 202,
        data: { message: "queued" },
      });

      const { result } = renderHook(() => useEvaluateRule(), {
        wrapper: createQueryWrapper(queryClient),
      });
      result.current.mutate({
        queueId: "queue-1",
        ruleId: "rule-1",
        rule: datasetRule,
      });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
      expect(queryClient.getQueryState(keys.rows)?.isInvalidated).toBe(false);
      expect(queryClient.getQueryState(keys.summary)?.isInvalidated).toBe(
        false,
      );
    });

    it.each([
      [
        "failed deliveries",
        { added: 0, duplicates: 0, failed: 3, outcome: "partial" },
        "Rule evaluated: 0 items added, 0 duplicates skipped. 3 items failed; the next run tries again.",
        { variant: "warning", autoHideDuration: 8000 },
      ],
      [
        "deferred deliveries",
        { added: 1, duplicates: 0, failed: 0, deferred: 2, outcome: "partial" },
        "Rule evaluated: 1 items added, 0 duplicates skipped. 2 items wait for a later run.",
        { variant: "info", autoHideDuration: 8000 },
      ],
      [
        "a complete run",
        { added: 2, duplicates: 1, failed: 0, outcome: "complete" },
        "Rule evaluated: 2 items added, 1 duplicates skipped",
        { variant: "success" },
      ],
    ])(
      "shows the run outcome toast for %s",
      async (_label, runResult, message, options) => {
        axios.post.mockResolvedValueOnce({
          status: 200,
          data: { result: runResult },
        });

        const { result } = renderHook(() => useEvaluateRule(), {
          wrapper: createQueryWrapper(),
        });
        result.current.mutate({ queueId: "queue-1", ruleId: "rule-1" });

        await waitFor(() => {
          expect(result.current.isSuccess).toBe(true);
        });
        expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
        expect(enqueueSnackbar).toHaveBeenCalledWith(message, options);
      },
    );
  });

  describe("useExportToDataset", () => {
    it("warns when some items are refused due to unavailable content", async () => {
      axios.post.mockResolvedValueOnce({
        data: {
          result: {
            dataset_id: "ds-1",
            dataset_name: "X",
            rows_created: 2,
            rows_refused: 1,
            refused_item_ids: ["item-1"],
            columns: ["input"],
          },
        },
      });

      const { result } = renderHook(() => useExportToDataset(), {
        wrapper: createQueryWrapper(),
      });
      result.current.mutate({ queueId: "queue-1", dataset_name: "X" });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        '2 rows exported to dataset "X". 1 item was not exported because their full content is unavailable.',
        { variant: "warning" },
      );
    });

    it("shows success toast unchanged when zero items are refused", async () => {
      axios.post.mockResolvedValueOnce({
        data: {
          result: {
            dataset_id: "ds-1",
            dataset_name: "X",
            rows_created: 3,
            rows_refused: 0,
            refused_item_ids: [],
            columns: ["input"],
          },
        },
      });

      const { result } = renderHook(() => useExportToDataset(), {
        wrapper: createQueryWrapper(),
      });
      result.current.mutate({ queueId: "queue-1", dataset_name: "X" });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        '3 rows exported to dataset "X"',
        { variant: "success" },
      );
    });

    it("warns with plural wording when all items are refused", async () => {
      axios.post.mockResolvedValueOnce({
        data: {
          result: {
            dataset_id: "ds-1",
            dataset_name: "X",
            rows_created: 0,
            rows_refused: 2,
            refused_item_ids: ["item-1", "item-2"],
            columns: ["input"],
          },
        },
      });

      const { result } = renderHook(() => useExportToDataset(), {
        wrapper: createQueryWrapper(),
      });
      result.current.mutate({ queueId: "queue-1", dataset_name: "X" });

      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
      });
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        '0 rows exported to dataset "X". 2 items were not exported because their full content is unavailable.',
        { variant: "warning" },
      );
    });
  });
});
