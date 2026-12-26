import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "src/components/snackbar";
import axios from "src/utils/axios";
import {
  annotationQueueEndpoints,
  annotationQueueKeys,
  queueItemKeys,
} from "./annotation-queues";

const PAGE_LIMIT = 100;
const MAX_PAGES = 50;
const BATCH_SIZE = 100;

function extractPageItems(response) {
  const result = response?.data?.result || response?.data || {};
  const results = Array.isArray(result.results)
    ? result.results
    : Array.isArray(result)
      ? result
      : [];
  const count =
    typeof result.count === "number" ? result.count : results.length;
  return { results, count };
}

function toStandardAddEntry(item) {
  const sourceType = item?.source_type ?? item?.sourceType;
  const sourceId = item?.source_id ?? item?.sourceId;
  if (!sourceType || sourceId == null || sourceId === "") return null;
  const metadata =
    item?.metadata && typeof item.metadata === "object" ? item.metadata : {};
  return {
    source_type: sourceType,
    source_id: String(sourceId),
    metadata,
  };
}

function toPairwiseSource(source) {
  const sourceType = source?.source_type ?? source?.sourceType;
  const sourceId = source?.source_id ?? source?.sourceId;
  if (!sourceType || sourceId == null || sourceId === "") return null;
  const projectId = source?.project_id ?? source?.projectId;
  return {
    source_type: sourceType,
    source_id: String(sourceId),
    ...(projectId ? { project_id: String(projectId) } : {}),
  };
}

function toPairwiseAddEntry(item) {
  const sourceA = toPairwiseSource(item?.source_a ?? item?.sourceA);
  const sourceB = toPairwiseSource(item?.source_b ?? item?.sourceB);
  if (!sourceA || !sourceB) return null;
  return {
    source_a: sourceA,
    source_b: sourceB,
  };
}

/**
 * Copy all items from `sourceQueueId` into `targetQueueId` in bounded pages/batches.
 * Preserves source references and metadata while starting fresh without annotations.
 */
export async function copyAnnotationQueueItems({
  sourceQueueId,
  targetQueueId,
  mode = "standard",
}) {
  if (!sourceQueueId || !targetQueueId) {
    return { totalCopied: 0, failedBatches: 0 };
  }

  const collected = [];
  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const response = await axios.get(
      annotationQueueEndpoints.items(sourceQueueId),
      { params: { page, limit: PAGE_LIMIT, ordering: "created_at" } },
    );
    const { results, count } = extractPageItems(response);
    collected.push(...results);
    if (results.length < PAGE_LIMIT || collected.length >= count) {
      break;
    }
  }

  if (collected.length === 0) {
    return { totalCopied: 0, failedBatches: 0 };
  }

  const isPairwise = mode === "pairwise";
  const entries = collected
    .map(isPairwise ? toPairwiseAddEntry : toStandardAddEntry)
    .filter(Boolean);
  const unmappedCount = collected.length - entries.length;

  if (entries.length === 0) {
    return { totalCopied: 0, failedBatches: 0, unmappedCount };
  }

  const endpoint = isPairwise
    ? annotationQueueEndpoints.addPairs(targetQueueId)
    : annotationQueueEndpoints.addItems(targetQueueId);
  const payloadKey = isPairwise ? "pairs" : "items";

  let totalCopied = 0;
  let failedBatches = 0;
  const copyBatch = async (batch) => {
    try {
      await axios.post(endpoint, { [payloadKey]: batch });
      totalCopied += batch.length;
    } catch (error) {
      const status = error?.statusCode ?? error?.response?.status;
      // One source that is gone refuses a whole batch of pairs (400), so the
      // other pairs of the batch are copied one by one.
      if (isPairwise && status === 400 && batch.length > 1) {
        for (const entry of batch) await copyBatch([entry]);
        return;
      }
      failedBatches += 1;
    }
  };
  for (let i = 0; i < entries.length; i += BATCH_SIZE) {
    await copyBatch(entries.slice(i, i + BATCH_SIZE));
  }

  return { totalCopied, failedBatches, unmappedCount };
}

export const useCopyAnnotationQueueItems = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: copyAnnotationQueueItems,
    onSuccess: (result, variables) => {
      queryClient.invalidateQueries({ queryKey: annotationQueueKeys.all });
      if (variables?.targetQueueId) {
        queryClient.invalidateQueries({
          queryKey: annotationQueueKeys.detail(variables.targetQueueId),
        });
        queryClient.invalidateQueries({
          queryKey: queueItemKeys.all(variables.targetQueueId),
        });
      }
      if (result?.failedBatches > 0 || result?.unmappedCount > 0) {
        enqueueSnackbar(
          "Queue created, but some items could not be copied from the original queue.",
          { variant: "warning" },
        );
      }
    },
    onError: () => {
      enqueueSnackbar(
        "Queue created, but copying items from the original queue failed.",
        { variant: "warning" },
      );
    },
  });
};
