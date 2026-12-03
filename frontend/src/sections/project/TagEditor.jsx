import PropTypes from "prop-types";
import React, { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";
import {
  fetchProjectDetail,
  projectDetailQueryKey,
} from "src/api/project/project-detail";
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

const fetchAllKnownTags = async ({ signal } = {}) => {
  const projects = await fetchAllObserveProjects({ signal });
  const tagSet = new Set();
  projects.forEach((p) => (p.tags || []).forEach((t) => tagSet.add(t)));
  return Array.from(tagSet).sort();
};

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

const TagEditor = ({ projectId, tags: listTags }) => {
  const [opened, setOpened] = useState(false);
  const queryClient = useQueryClient();

  const projectQueryKey = projectDetailQueryKey(projectId);

  // A grid row passes the tags its list page already returned. Then this row
  // reads nothing itself; without them (the project header) it reads the
  // shared project detail once.
  const hasListTags = Array.isArray(listTags);

  const { data: detailTags, isError: isDetailError } = useQuery({
    queryKey: projectQueryKey,
    queryFn: () => fetchProjectDetail(projectId),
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

  const saveScopeId = `project-tags-${projectId}`;
  // Saves for this project still pending, including the one settling now
  // (it counts as pending until its callbacks finish).
  const countProjectSaves = () =>
    queryClient.isMutating({
      predicate: (m) => m.options.scope?.id === saveScopeId,
    });

  const mutation = useMutation({
    // Saves for one project run one after another, so they reach the server
    // and settle in the order the user made them.
    scope: { id: saveScopeId },
    mutationFn: (newTags) => updateProjectTags(projectId, newTags),
    onMutate: async (newTags) => {
      // A list-fed row shows the pending tags from the mutation itself (below)
      // and keeps no project detail entry to snapshot.
      if (hasListTags) return {};
      // The header can only save once its detail has loaded (see `disabled`
      // below), so there is a cached response to protect from a refetch.
      if (queryClient.getQueryData(projectQueryKey) !== undefined) {
        await queryClient.cancelQueries({
          queryKey: projectQueryKey,
          exact: true,
        });
      }
      const prev = queryClient.getQueryData(projectQueryKey);
      // Optimistically set new tags on the cached project detail
      queryClient.setQueryData(projectQueryKey, (current) =>
        withProjectTags(current, newTags),
      );
      return { prev };
    },
    onSuccess: async (savedTags) => {
      if (!hasListTags) {
        // The header already shows these tags (onMutate). Only the cached
        // list pages need them.
        patchListPages(queryClient, projectId, savedTags);
        return;
      }
      // A list refetch that started before the save would land after the
      // patch with the old tags. Stop it, patch, then run it again: started
      // now, it reads the saved tags. Pages still on their first read are
      // left alone, since cancelling those would leave them without data.
      const interrupted = queryClient.getQueryCache().findAll({
        queryKey: ["observe-projects"],
        predicate: (query) =>
          query.state.data !== undefined &&
          query.state.fetchStatus === "fetching",
      });
      if (interrupted.length > 0) {
        await queryClient.cancelQueries({
          queryKey: ["observe-projects"],
          predicate: (query) => interrupted.includes(query),
        });
      }
      patchListPages(queryClient, projectId, savedTags);
      // Keep the project header's cached detail in step with a grid save.
      queryClient.setQueryData(projectQueryKey, (current) =>
        withProjectTags(current, savedTags),
      );
      setSaved({ base: listTags, tags: savedTags });
      if (interrupted.length > 0) {
        queryClient.refetchQueries({
          queryKey: ["observe-projects"],
          predicate: (query) => interrupted.includes(query),
        });
      }
    },
    onError: (_err, _newTags, context) => {
      // Revert on error, unless a later save for this project is queued: its
      // tags are on screen and the last save to settle refreshes from the
      // server.
      if (!hasListTags && countProjectSaves() <= 1) {
        queryClient.setQueryData(projectQueryKey, context?.prev);
      }
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
    onSettled: (_data, error) => {
      // While another save for this project is still queued, its pending tags
      // are on screen; a refetch now would show this save's older result and
      // a further click would build on it. The last save refreshes.
      if (countProjectSaves() > 1) return;
      queryClient.invalidateQueries({
        queryKey: projectQueryKey,
        exact: true,
      });
      queryClient.invalidateQueries({
        queryKey: ["observe-projects"],
        // A list-fed row already holds the server's saved tags (onSuccess),
        // so this save adds no list read of its own: when list reads go to a
        // replica, one sent right now could return the old tags. (Reads this
        // save interrupted are re-run in onSuccess, since something else
        // asked for them; that narrow case accepts the replica risk.)
        ...(hasListTags && !error ? { refetchType: "none" } : {}),
      });
      queryClient.invalidateQueries({ queryKey: ["all-known-tags"] });
    },
  });

  // List-fed rows show the tags being saved while the request is pending,
  // then what this row saved while the list still shows the value it
  // replaced, then the list's own value.
  let tags = detailTags ?? [];
  if (hasListTags) {
    if (mutation.isPending && Array.isArray(mutation.variables)) {
      tags = mutation.variables;
    } else if (saved && saved.base === listTags) {
      tags = saved.tags;
    } else {
      tags = listTags;
    }
  }

  // The header edits the tags it read: until that read has landed its list is
  // empty, and a save would replace the project's tags with only the new one.
  const headerNotLoaded = !hasListTags && detailTags === undefined;

  return (
    <TagPicker
      tags={tags}
      knownTags={allKnownTags}
      onChange={(next) => mutation.mutate(next)}
      onOpen={() => setOpened(true)}
      knownError={isKnownTagsError}
      knownFetching={isKnownTagsFetching}
      onRetryKnown={() => refetchKnownTags()}
      disabled={headerNotLoaded}
      disabledReason={
        isDetailError ? "Tags could not be loaded" : "Loading tags"
      }
    />
  );
};

TagEditor.propTypes = {
  projectId: PropTypes.string.isRequired,
  tags: PropTypes.arrayOf(PropTypes.string),
};

export default TagEditor;
