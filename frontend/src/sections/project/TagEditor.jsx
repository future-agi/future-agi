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

const TagEditor = ({ projectId }) => {
  const [opened, setOpened] = useState(false);
  const queryClient = useQueryClient();

  const projectQueryKey = projectDetailQueryKey(projectId);

  const { data: tags = [] } = useQuery({
    queryKey: projectQueryKey,
    queryFn: () => fetchProjectDetail(projectId),
    select: selectProjectTags,
    enabled: !!projectId,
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

  const mutation = useMutation({
    mutationFn: (newTags) => updateProjectTags(projectId, newTags),
    onMutate: async (newTags) => {
      // Cancel outgoing refetches so they cannot overwrite the optimistic
      // tags. With no cached detail there is nothing to overwrite, and the
      // in-flight read is the page's first project detail GET (the query is
      // shared): cancelling it would leave the page unconfirmed until onSettled.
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
    onError: (_err, _newTags, context) => {
      queryClient.setQueryData(projectQueryKey, context?.prev);
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: projectQueryKey,
        exact: true,
      });
      queryClient.invalidateQueries({ queryKey: ["observe-projects"] });
      queryClient.invalidateQueries({ queryKey: ["all-known-tags"] });
    },
  });

  return (
    <TagPicker
      tags={tags}
      knownTags={allKnownTags}
      onChange={(next) => mutation.mutate(next)}
      onOpen={() => setOpened(true)}
      knownError={isKnownTagsError}
      knownFetching={isKnownTagsFetching}
      onRetryKnown={() => refetchKnownTags()}
    />
  );
};

TagEditor.propTypes = {
  projectId: PropTypes.string.isRequired,
};

export default TagEditor;
