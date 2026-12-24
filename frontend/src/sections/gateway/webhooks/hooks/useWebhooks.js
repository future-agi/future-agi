import {
  useQuery,
  useMutation,
  useQueryClient,
  keepPreviousData,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { isAlreadyDeliveredRefusal } from "../webhookErrors";
import { isAwaitingDelivery, withoutEarlierAttempt } from "../webhookEvents";

const WH_KEY = "agentcc-webhooks";
const WH_EVENT_KEY = "agentcc-webhook-events";
const WH_RETRY_KEY = "agentcc-webhook-event-retry";
const DELIVERY_POLL_MS = 5000;
const RETRY_WATCH_MS = 60000;

const hasQueuedDelivery = (rows) => Boolean(rows?.some(isAwaitingDelivery));

function retriedRecently(client) {
  return client
    .getMutationCache()
    .findAll({ mutationKey: [WH_RETRY_KEY], status: "success" })
    .some(({ state }) => Date.now() - state.submittedAt < RETRY_WATCH_MS);
}

function withoutToast(error) {
  const { result: _toastedByApp, ...quiet } = error;
  return quiet;
}

// A list can return stale data even after a previous read confirmed a PATCH.
// Once we acknowledge a rename, only a newer server version may replace it.
const nameWritesByClient = new WeakMap();
function nameWrites(client) {
  if (!nameWritesByClient.has(client)) {
    nameWritesByClient.set(client, { sequence: 0, byId: new Map() });
  }
  return nameWritesByClient.get(client);
}

function withName(row, name) {
  return row.name === name ? row : { ...row, name };
}

export function useWebhooks() {
  const writes = nameWrites(useQueryClient());
  return useQuery({
    queryKey: [WH_KEY],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(endpoints.gateway.webhooks.list, {
        signal,
      });
      const rows = data.result || [];
      if (signal.aborted) return rows;
      return rows.map((row) => {
        const write = writes.byId.get(row.id);
        if (!write?.reconcileName) return row;
        const updatedAt = Date.parse(row.updated_at);
        const newer = Number.isFinite(write.updatedAt)
          ? updatedAt > write.updatedAt
          : Number.isFinite(updatedAt) && row.name === write.name;
        if (newer) {
          write.name = row.name;
          write.updatedAt = updatedAt;
        }
        return withName(row, write.name);
      });
    },
    staleTime: 30000,
    placeholderData: keepPreviousData,
  });
}

export function useWebhookDetail(id) {
  return useQuery({
    queryKey: [WH_KEY, "detail", id],
    queryFn: async () => {
      const { data } = await axios.get(endpoints.gateway.webhooks.detail(id));
      return data.result;
    },
    enabled: Boolean(id),
    staleTime: 15000,
  });
}

// The app-wide error handler looks at variables.options.meta before showing
// a failing request. Keep that decision with the request: after a timeout,
// two requests can be outstanding, and one may need a toast when the other
// already has feedback in the page.
function useReportedMutation(pageReports, request, handlers) {
  const mutation = useMutation({
    ...handlers,
    mutationFn: async ({ payload, options }) => {
      try {
        return await request(payload);
      } catch (err) {
        options.meta.errorHandled = Boolean(pageReports?.(err));
        throw err;
      }
    },
  });
  const withReporting = (run) => (payload, callbacks) =>
    run({ payload, options: { meta: { errorHandled: false } } }, callbacks);
  return {
    ...mutation,
    variables: mutation.variables?.payload,
    mutate: withReporting(mutation.mutate),
    mutateAsync: withReporting(mutation.mutateAsync),
  };
}

function useWebhookSave(pageReports, request, nameWriteHandlers) {
  const qc = useQueryClient();
  return useReportedMutation(pageReports, request, {
    onMutate: nameWriteHandlers?.onMutate,
    // A save has replied even if the follow-up read is still outstanding.
    onSuccess: (result, { payload }, sequence) => {
      if (nameWriteHandlers?.acknowledge(result, payload, sequence) === false)
        return;
      void qc.invalidateQueries({ queryKey: [WH_KEY] });
    },
  });
}

export function useCreateWebhook({ pageReports } = {}) {
  return useWebhookSave(pageReports, async (payload) => {
    const { data } = await axios.post(
      endpoints.gateway.webhooks.create,
      payload,
    );
    return data.result;
  });
}

export function useUpdateWebhook({ pageReports } = {}) {
  const qc = useQueryClient();
  const writes = nameWrites(qc);
  return useWebhookSave(
    pageReports,
    async ({ id, ...payload }) => {
      const { data } = await axios.patch(
        endpoints.gateway.webhooks.update(id),
        payload,
      );
      return data.result;
    },
    {
      onMutate: () => ++writes.sequence,
      acknowledge: (result, payload, sequence) => {
        const { id } = payload;
        const previous = writes.byId.get(id);
        // A timed-out older write can reply after a newer one. It must not
        // replace the newer acknowledgement or start another list refresh.
        if (previous && previous.sequence >= sequence) return false;
        const name = result?.name ?? payload.name;
        const cached = qc.getQueryData([WH_KEY])?.find((row) => row.id === id);
        writes.byId.set(id, {
          sequence,
          name,
          updatedAt: Date.parse(result?.updated_at),
          reconcileName:
            name != null && (cached?.name !== name || previous?.reconcileName),
        });
        if (cached && name != null && name !== cached.name) {
          qc.setQueryData([WH_KEY], (rows) =>
            rows.map((row) => (row.id === id ? withName(row, name) : row)),
          );
        }
        return true;
      },
    },
  );
}

export function useDeleteWebhook() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id) => {
      const { data } = await axios.delete(
        endpoints.gateway.webhooks.delete(id),
      );
      return data.result;
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: [WH_KEY] }),
  });
}

export function useTestWebhook() {
  const qc = useQueryClient();
  return useMutation({
    // A test sends a real request. Retry only after another explicit click,
    // even when the surrounding client has a default mutation retry policy.
    retry: false,
    mutationFn: async (id) => {
      const { data } = await axios.post(endpoints.gateway.webhooks.test(id));
      return data.result;
    },
    onSuccess: (_result, id) => {
      // The API accepts both receiver success and rejection. Both may record
      // an attempt: refresh the overview and invalidate this endpoint's lists.
      // Do not delay the inline receiver result while those reads complete.
      void qc.invalidateQueries({
        queryKey: [WH_EVENT_KEY],
        predicate: ({ queryKey }) => {
          const webhookId = queryKey[1]?.webhook_id;
          return !webhookId || String(webhookId) === String(id);
        },
      });
    },
  });
}

export function useWebhookEvents(params = {}) {
  const qc = useQueryClient();
  const queryKey = [WH_EVENT_KEY, params];
  const isWatching = (rows) =>
    hasQueuedDelivery(rows) ||
    Boolean(rows && params.status && retriedRecently(qc));
  return useQuery({
    queryKey,
    queryFn: async () => {
      try {
        const { data } = await axios.get(endpoints.gateway.webhookEvents.list, {
          params,
        });
        return (data.result || []).map(withoutEarlierAttempt);
      } catch (error) {
        throw isWatching(qc.getQueryData(queryKey))
          ? withoutToast(error)
          : error;
      }
    },
    refetchInterval: ({ state }) =>
      isWatching(state.data) ? DELIVERY_POLL_MS : false,
    staleTime: 15000,
    placeholderData: keepPreviousData,
  });
}

export function useRetryWebhookEvent({ pageReports } = {}) {
  const qc = useQueryClient();
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: [WH_EVENT_KEY] });
  };
  return useReportedMutation(
    pageReports,
    async (id) => {
      const { data } = await axios.post(
        endpoints.gateway.webhookEvents.retry(id),
      );
      return data.result;
    },
    {
      mutationKey: [WH_RETRY_KEY],
      retry: false,
      onSuccess: refresh,
      onError: (error) => {
        if (isAlreadyDeliveredRefusal(error)) refresh();
      },
    },
  );
}
