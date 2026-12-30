// Maintainer hooks (SPEC §9.4). Only pages behind `isMaintainer` use them; the
// server enforces every action regardless.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  hubDelete,
  hubGet,
  hubGetBlob,
  hubGetFresh,
  hubGetText,
  hubPost,
} from "./client";
import { hubApi } from "./endpoints";
import { hubKeys, noRetryOn4xx, quiet } from "./queries-catalog";

const R = hubApi.review;

export const reviewKeys = {
  queue: (params) => ["omega-hub", "review", "queue", params],
  submission: (id) => ["omega-hub", "review", "submission", id],
  diff: (id) => ["omega-hub", "review", "diff", id],
  file: (id, path) => ["omega-hub", "review", "file", id, path],
  picture: (id, path) => ["omega-hub", "review", "picture", id, path],
  reports: (status) => ["omega-hub", "review", "reports", status],
  picks: () => ["omega-hub", "review", "picks"],
  publishers: (params) => ["omega-hub", "review", "publishers", params],
  blocklist: () => ["omega-hub", "review", "blocklist"],
  audit: (params) => ["omega-hub", "review", "audit", params],
  likers: (p, n) => ["omega-hub", "review", "likers", p, n],
};

const useRead = (queryKey, queryFn, options = {}) =>
  useQuery({ queryKey, queryFn, retry: noRetryOn4xx, meta: quiet, ...options });

export const useReviewQueue = (params, enabled = true) =>
  useRead(reviewKeys.queue(params), () => hubGet(R.queue, params), {
    enabled,
    refetchInterval: 20000,
  });

export const useReviewSubmission = (id, enabled = true) =>
  useRead(reviewKeys.submission(id), () => hubGet(R.submission(id)), {
    enabled: Boolean(enabled && id),
    // With no checker running the recheck is off: ask until one runs again.
    // Only while the submission is in a state that has a recheck. And while
    // the checks run again, until they have answered.
    refetchInterval: ({ state: { data } }) =>
      ["received", "checking"].includes(data?.status) ? 5000 :
      data?.checkerRunning === false &&
      ["in_review", "check_error"].includes(data.status)
        ? 30000
        : false,
  });

export const useReviewDiff = (id, enabled = true) =>
  useRead(reviewKeys.diff(id), () => hubGet(R.diff(id)), {
    enabled: Boolean(enabled && id),
  });

export const useReviewFile = (id, path) =>
  useRead(reviewKeys.file(id, path), () => hubGetText(R.file(id, path)), {
    enabled: Boolean(id && path),
    staleTime: Infinity,
  });

// A picture of the submission as a Blob: the address needs the signed-in
// session, which an <img> does not send.
export const useReviewPicture = (id, path) =>
  useRead(reviewKeys.picture(id, path), () => hubGetBlob(R.file(id, path)), {
    enabled: Boolean(id && path),
    staleTime: Infinity,
  });

export const useReviewReports = (status = "open", enabled = true) =>
  useRead(reviewKeys.reports(status), () => hubGet(R.reports, { status }), {
    enabled,
  });

export const useReviewPicks = (enabled = true) =>
  useRead(reviewKeys.picks(), () => hubGet(R.picks), { enabled });

// While a longer list or another search loads, the rows on the page stay. The
// other tab is another list, so its rows are never shown for this one.
export const useReviewPublishers = (params, enabled = true) =>
  useRead(reviewKeys.publishers(params), () => hubGet(R.publishers, params), {
    enabled,
    placeholderData: (rows, query) =>
      query?.queryKey[3]?.verification === params.verification
        ? rows
        : undefined,
  });

export const useReviewBlocklist = (enabled = true) =>
  useRead(reviewKeys.blocklist(), () => hubGet(R.blocklist), { enabled });

export const useReviewAudit = (params, enabled = true) =>
  useRead(reviewKeys.audit(params), () => hubGet(R.audit, params), { enabled });

export const useLikers = (publisher, name, enabled) =>
  useRead(
    reviewKeys.likers(publisher, name),
    () => hubGet(R.likers(publisher, name)),
    {
      enabled: Boolean(enabled),
    },
  );

function useReviewMutation(mutationFn, invalidate, onError) {
  const client = useQueryClient();
  return useMutation({
    mutationFn,
    meta: quiet,
    onError,
    onSuccess: () =>
      Promise.all(
        invalidate.map((queryKey) => client.invalidateQueries({ queryKey })),
      ),
  });
}

const reviewAll = ["omega-hub", "review"];
const publicAll = hubKeys.all;

export const useStartReview = (id) =>
  useReviewMutation(
    (takeOver) => hubPost(takeOver ? R.takeOver(id) : R.start(id)),
    [reviewKeys.submission(id), ["omega-hub", "review", "queue"]],
  );

export const useDecision = (id) =>
  useReviewMutation(
    (payload) => hubPost(R.decision(id), payload),
    [reviewAll, publicAll],
  );

export const useRecheck = (id) => {
  const client = useQueryClient();
  return useReviewMutation(
    () => hubPost(R.recheck(id)),
    [reviewAll],
    // The checker went silent after the page was read: read it again, so the
    // recheck goes off and the page asks until one runs.
    (error) => {
      if (error?.code === "OMEGA_HUB_CHECKER_NOT_RUNNING") {
        client.invalidateQueries({ queryKey: reviewKeys.submission(id) });
      }
    },
  );
};

export const useResolveReport = () =>
  useReviewMutation(
    ({ id, ...data }) => hubPost(R.resolveReport(id), data),
    [reviewAll, publicAll],
  );

export const useEntryAction = (publisher, name) =>
  useReviewMutation(
    ({ action, ...data }) =>
      hubPost(R.entryAction(publisher, name, action), data),
    [publicAll],
  );

// The browser may keep the answer "removed" from before the restore. So the
// entry is asked for past that store first, then the page reads everything
// again; also when somebody else had changed the entry in the meantime.
// `onRefused` hears of a refusal before that, because the page then draws anew.
export const useRestoreEntry = (publisher, name, onRefused) => {
  const client = useQueryClient();
  const readAgain = async () => {
    await hubGetFresh(hubApi.entry(publisher, name)).catch(() => undefined);
    await client.invalidateQueries({ queryKey: publicAll });
  };
  return useMutation({
    mutationFn: (data) =>
      hubPost(R.entryAction(publisher, name, "restore"), data),
    meta: quiet,
    onSuccess: readAgain,
    onError: (error) => {
      onRefused(error.message);
      return error?.status === 409 ? readAgain() : undefined;
    },
  });
};

// Refused: somebody else changed the version or the entry after the page was
// read, so the page reads them again.
const useVersionAction = (post) => {
  const client = useQueryClient();
  return useReviewMutation(post, [publicAll], (error) => {
    if (error?.status === 409) {
      client.invalidateQueries({ queryKey: publicAll });
    }
  });
};

export const useMaintainerYank = (publisher, name) =>
  useVersionAction(({ version, reason }) =>
    hubPost(R.yank(publisher, name, version), { reason }),
  );

export const useMaintainerUnyank = (publisher, name) =>
  useVersionAction(({ version, note }) =>
    hubPost(R.unyank(publisher, name, version), { note }),
  );

export const useAddPick = () =>
  useReviewMutation(
    (data) => hubPost(R.picks, data),
    [reviewKeys.picks(), hubKeys.picks()],
  );

export const useRemovePick = () =>
  useReviewMutation(
    (id) => hubDelete(R.pick(id)),
    [reviewKeys.picks(), hubKeys.picks()],
  );

// Refused: the publisher or its entries changed after the list was read.
export const usePublisherAction = () => {
  const client = useQueryClient();
  return useReviewMutation(
    ({ handle, action, ...data }) =>
      hubPost(R.publisherAction(handle, action), data),
    [reviewAll, publicAll],
    (error) => {
      if (error?.status === 409) {
        client.invalidateQueries({ queryKey: reviewAll });
      }
    },
  );
};

export const useAddBlock = () =>
  useReviewMutation(
    (data) => hubPost(R.blocklist, data),
    [reviewKeys.blocklist(), publicAll],
  );

export const useLiftBlock = () =>
  useReviewMutation(
    (id) => hubPost(R.liftBlock(id)),
    [reviewKeys.blocklist(), publicAll],
  );
