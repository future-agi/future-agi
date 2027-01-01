import PropTypes from "prop-types";
import React, { useContext, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { fetchObserveKnownTags } from "src/api/project/observe-project-list";
import {
  fetchProjectDetail,
  fetchProjectDetailWithTracesAndSeed,
  projectDetailQueryKey,
  projectDetailWithTracesQueryKey,
} from "src/api/project/project-detail";
import { ProjectDetailTracesContext } from "src/api/project/projectDetailTracesContext";
import TagPicker from "src/components/tag-picker";

// Tags come from the project detail response, read through the shared
// project detail query so the page and this editor send one request.
const projectFromResponse = (response) =>
  response?.data?.result || response?.data;

const selectProjectTags = (response) =>
  projectFromResponse(response)?.tags || [];

const withProjectTags = (response, tags) => {
  if (!response?.data) return response;
  if (response.data.result) {
    return {
      ...response,
      data: {
        ...response.data,
        result: { ...response.data.result, tags },
      },
    };
  }
  return { ...response, data: { ...response.data, tags } };
};

const updateProjectTags = async (projectId, tags) => {
  const { data } = await axios.patch(
    apiPath("/tracer/project/{id}/tags/", { id: projectId }),
    { tags },
  );
  return data?.result?.tags || tags;
};

const fetchAllKnownTags = async ({ signal } = {}) =>
  fetchObserveKnownTags({ signal });

// Put a project's saved tags into every cached Observe project page, so a grid
// row that renders from the list shows them before the list is read again.
const patchListPages = (queryClient, projectId, tags) => {
  queryClient.setQueriesData({ queryKey: ["observe-projects"] }, (page) => {
    if (!Array.isArray(page?.rows)) return page;
    if (!page.rows.some((row) => row?.id === projectId)) return page;
    return {
      ...page,
      rows: page.rows.map((row) =>
        row?.id === projectId ? { ...row, tags } : row,
      ),
    };
  });
};

// Header only: per project, the detail the server last confirmed while saves
// are pending, so a failed save rolls back to it even when an earlier queued
// save failed too. Module level, so an editor remounted for the same project
// (callers key it by project) shares it; cleared when a project's last save
// settles.
const confirmedByProject = new Map();

// Only tag saves are counted: other mutations (e.g. annotations) also carry
// a projectId in their variables.
const TAG_SAVE_KEY = ["project-tags", "save"];

const TagEditor = ({
  projectId,
  projectName,
  tags: listTags,
  variant,
  listRefreshFailed = false,
  onRetryList,
  readOnly = false,
}) => {
  const [opened, setOpened] = useState(false);
  const queryClient = useQueryClient();
  const includeTraces = useContext(ProjectDetailTracesContext);
  const detailKeyFor = (id) =>
    includeTraces
      ? projectDetailWithTracesQueryKey(id)
      : projectDetailQueryKey(id);
  const siblingKeyFor = (id) =>
    includeTraces
      ? projectDetailQueryKey(id)
      : projectDetailWithTracesQueryKey(id);
  const patchCachedTags = (key, nextTags) => {
    if (queryClient.getQueryData(key) !== undefined) {
      queryClient.setQueryData(key, (current) =>
        withProjectTags(current, nextTags),
      );
    }
  };

  // A grid row passes the tags its list page already returned. Then this row
  // reads nothing itself; without them (the project header) it reads the
  // shared project detail once.
  const hasListTags = Array.isArray(listTags);

  const {
    data: detailTags,
    isError: isDetailError,
    isFetching: isDetailFetching,
    refetch: refetchDetail,
  } = useQuery({
    // eslint-disable-next-line @tanstack/query/exhaustive-deps -- both helper keys include projectId and branch on includeTraces; queryClient only seeds cache
    queryKey: includeTraces
      ? projectDetailWithTracesQueryKey(projectId)
      : projectDetailQueryKey(projectId),
    queryFn: () =>
      includeTraces
        ? fetchProjectDetailWithTracesAndSeed(queryClient, projectId)
        : fetchProjectDetail(projectId),
    select: selectProjectTags,
    enabled: !!projectId && !hasListTags,
    staleTime: 30_000,
  });

  const {
    data: allKnownTags = [],
    isError: isKnownTagsError,
    isFetching: isKnownTagsFetching,
    refetch: refetchKnownTags,
  } = useQuery({
    queryKey: ["all-known-tags"],
    queryFn: ({ signal }) => fetchAllKnownTags({ signal }),
    enabled: opened,
    staleTime: 60_000,
    retry: false,
  });

  // The tags this row last saved, with the list value they replaced. While the
  // row still gets that same list value (e.g. the grid keeps the previous
  // page's rows on screen as placeholder data, which no cache patch reaches),
  // the saved tags are the newer truth.
  const [saved, setSaved] = useState(null);
  // Every save carries the project it was made for. Options of a pending
  // mutation follow the latest render, so reading the project from the render
  // could send a queued save to another project after a switch. Callers key
  // the editor by project (the header does), so the queue scope below stays
  // per project too.
  const scopeFor = (id) => `project-tags-${id}`;
  // Saves for a project still pending, including the one settling now (it
  // counts as pending until its callbacks finish). Counted by the save's own
  // variables, which never change.
  const countSaves = (id) =>
    queryClient.isMutating({
      mutationKey: TAG_SAVE_KEY,
      predicate: (m) => m.state.variables?.projectId === id,
    });

  const mutation = useMutation({
    mutationKey: TAG_SAVE_KEY,
    // Saves for one project run one after another, so they reach the server
    // and settle in the order the user made them.
    scope: { id: scopeFor(projectId) },
    mutationFn: ({ projectId: id, tags: newTags }) =>
      updateProjectTags(id, newTags),
    onMutate: async ({ projectId: id, tags: newTags, fromList }) => {
      const key = detailKeyFor(id);
      const siblingKey = siblingKeyFor(id);
      if (fromList) {
        // A list-fed row shows the pending tags from the mutation itself
        // (below). If the project's detail is cached (its header was open),
        // show them there too, so a header edit made meanwhile builds on them.
        const hasKey = queryClient.getQueryData(key) !== undefined;
        const hasSibling = queryClient.getQueryData(siblingKey) !== undefined;
        if (hasKey) {
          await queryClient.cancelQueries({ queryKey: key, exact: true });
        }
        if (hasSibling) {
          await queryClient.cancelQueries({
            queryKey: siblingKey,
            exact: true,
          });
        }
        if (hasKey || hasSibling) {
          if (countSaves(id) <= 1 || !confirmedByProject.has(id)) {
            confirmedByProject.set(
              id,
              queryClient.getQueryData(key) ??
                queryClient.getQueryData(siblingKey),
            );
          }
          patchCachedTags(key, newTags);
          patchCachedTags(siblingKey, newTags);
        }
        return {};
      }
      // The header only saves once its detail has loaded (see `disabled`
      // below), so there is a cached response to protect from a refetch.
      if (queryClient.getQueryData(key) !== undefined) {
        await queryClient.cancelQueries({ queryKey: key, exact: true });
      }
      if (queryClient.getQueryData(siblingKey) !== undefined) {
        await queryClient.cancelQueries({ queryKey: siblingKey, exact: true });
      }
      const prev = queryClient.getQueryData(key);
      // The first save of a run snapshots what the server last confirmed: no
      // other tag save pending, or none recorded yet (e.g. a grid save was
      // already in flight).
      if (countSaves(id) <= 1 || !confirmedByProject.has(id)) {
        confirmedByProject.set(id, prev);
      }
      // Optimistically set new tags on the cached project detail
      queryClient.setQueryData(key, (current) =>
        withProjectTags(current, newTags),
      );
      patchCachedTags(siblingKey, newTags);
      return { prev };
    },
    onSuccess: async (savedTags, { projectId: id, fromList, base }) => {
      if (!fromList) {
        if (confirmedByProject.has(id)) {
          confirmedByProject.set(
            id,
            withProjectTags(confirmedByProject.get(id), savedTags),
          );
        }
        // The header already shows these tags (onMutate). Only the cached
        // list pages need them.
        patchListPages(queryClient, id, savedTags);
        return;
      }
      // A list read in flight now may have started before the save and would
      // land with the old tags (a refetch, or a new page's first read while
      // this row is placeholder data). Stop it, patch, then run it again:
      // started now, it reads the saved tags. A read of this project's detail
      // (e.g. its header just opened) is stopped too; the invalidation in
      // onSettled sends it again once this project's last save settles.
      const interrupted = queryClient.getQueryCache().findAll({
        queryKey: ["observe-projects"],
        predicate: (query) => query.state.fetchStatus === "fetching",
      });
      if (interrupted.length > 0) {
        await queryClient.cancelQueries({
          queryKey: ["observe-projects"],
          predicate: (query) => interrupted.includes(query),
        });
      }
      const detailKey = detailKeyFor(id);
      const siblingKey = siblingKeyFor(id);
      for (const candidateKey of [detailKey, siblingKey]) {
        if (
          queryClient.getQueryState(candidateKey)?.fetchStatus === "fetching"
        ) {
          await queryClient.cancelQueries({
            queryKey: candidateKey,
            exact: true,
          });
        }
      }
      patchListPages(queryClient, id, savedTags);
      if (confirmedByProject.has(id)) {
        confirmedByProject.set(
          id,
          withProjectTags(confirmedByProject.get(id), savedTags),
        );
      }
      // Keep the project header's cached detail in step with a grid save,
      // unless a header save queued behind this one is on screen: it was
      // built on these tags and its own result follows.
      if (countSaves(id) <= 1) {
        patchCachedTags(detailKey, savedTags);
        patchCachedTags(siblingKey, savedTags);
      }
      setSaved({ base, tags: savedTags });
      if (interrupted.length > 0) {
        queryClient.refetchQueries({
          queryKey: ["observe-projects"],
          predicate: (query) => interrupted.includes(query),
        });
      }
    },
    onError: (_err, { projectId: id, fromList }, context) => {
      // Revert on error, unless a later save for this project is queued: its
      // tags are on screen and the last save to settle refreshes from the
      // server. Roll back to what the server last confirmed.
      if (countSaves(id) <= 1) {
        // A grid save only touched the detail if it was cached (onMutate).
        const restore = confirmedByProject.get(id) ?? context?.prev;
        if (!fromList || restore !== undefined) {
          const detailKey = detailKeyFor(id);
          const restoredTags = selectProjectTags(restore);
          if (!fromList || queryClient.getQueryData(detailKey) !== undefined) {
            queryClient.setQueryData(detailKey, restore);
          }
          patchCachedTags(siblingKeyFor(id), restoredTags);
        }
      }
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
    onSettled: (_data, error, { projectId: id, fromList }) => {
      // While another save for this project is still queued, its pending tags
      // are on screen; a refetch now would show this save's older result and
      // a further click would build on it. The last save refreshes.
      if (countSaves(id) > 1) return;
      confirmedByProject.delete(id);
      queryClient.invalidateQueries({
        queryKey: detailKeyFor(id),
        exact: true,
      });
      queryClient.invalidateQueries({
        queryKey: siblingKeyFor(id),
        exact: true,
        refetchType: "none",
      });
      queryClient.invalidateQueries({
        queryKey: ["observe-projects"],
        // A list-fed row already holds the server's saved tags (onSuccess),
        // so this save adds no list read of its own: when list reads go to a
        // replica, one sent right now could return the old tags. (List reads this
        // save interrupted are re-run in onSuccess, since something else
        // asked for them; that narrow case accepts the replica risk.)
        ...(fromList && !error ? { refetchType: "none" } : {}),
      });
      queryClient.invalidateQueries({ queryKey: ["all-known-tags"] });
    },
  });

  // List-fed rows show the tags being saved while the request is pending,
  // then what this row saved while the list still shows the value it
  // replaced, then the list's own value.
  const pending =
    mutation.isPending && mutation.variables?.projectId === projectId
      ? mutation.variables.tags
      : undefined;
  let tags = detailTags ?? [];
  if (hasListTags) {
    if (pending) {
      tags = pending;
    } else if (saved && saved.base === listTags) {
      tags = saved.tags;
    } else {
      tags = listTags;
    }
  }

  // The header edits the tags it read: until that read has landed its list is
  // empty, and a save would replace the project's tags with only the new one.
  const headerNotLoaded = !hasListTags && detailTags === undefined;

  // Whether edits may build on the tags on screen. A list row whose list
  // refresh failed keeps its last tags but pauses edits. The header keeps its
  // earlier rule: it waits only until its tags have loaded once, and a later
  // failed refresh leaves it editable. List cells always get an array from
  // the list, so in practice they only reach "ready" or "stale".
  let status = "ready";
  if (hasListTags) {
    if (listRefreshFailed) status = "stale";
  } else if (headerNotLoaded) {
    status = isDetailError ? "unavailable" : "loading";
  }

  const save = (next) => {
    // A picker left open while the header switched to a project whose tags
    // have not loaded must not save either, nor a list row whose list
    // refresh failed.
    if (readOnly || status !== "ready") return;
    mutation.mutate({
      projectId,
      tags: next,
      fromList: hasListTags,
      base: listTags,
    });
  };

  // The list cell shows loading and failure in place and still opens its
  // read-only view; the header keeps its disabled trigger until tags load.
  return (
    <TagPicker
      tags={tags}
      knownTags={allKnownTags}
      onChange={save}
      onOpen={() => setOpened(true)}
      onEditEnd={() => setOpened(false)}
      knownError={isKnownTagsError}
      knownFetching={isKnownTagsFetching}
      onRetryKnown={() => refetchKnownTags()}
      disabled={readOnly || (headerNotLoaded && variant !== "list")}
      disabledReason={
        readOnly
          ? "Viewers can't edit project tags. Ask a workspace admin for Member access."
          : isDetailError
            ? "Tags could not be loaded"
            : "Loading tags"
      }
      variant={variant}
      projectName={projectName}
      status={status}
      onRetryTags={hasListTags ? onRetryList : () => refetchDetail()}
      tagsFetching={!hasListTags && isDetailFetching}
    />
  );
};

TagEditor.propTypes = {
  projectId: PropTypes.string.isRequired,
  projectName: PropTypes.string,
  tags: PropTypes.arrayOf(PropTypes.string),
  // "list" for the Observe project list cell; see TagPicker.
  variant: PropTypes.oneOf(["picker", "list"]),
  // The list read behind `tags` failed to refresh; its last rows are shown.
  listRefreshFailed: PropTypes.bool,
  onRetryList: PropTypes.func,
  readOnly: PropTypes.bool,
};

export default TagEditor;
