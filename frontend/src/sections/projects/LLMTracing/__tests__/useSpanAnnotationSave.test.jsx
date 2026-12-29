import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ post: vi.fn(), enqueueSnackbar: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    project: { addAnnotationValuesForSpan: () => "/annotations/values/" },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: mocks.enqueueSnackbar }));

import { useSpanAnnotationSave } from "../useSpanAnnotationSave";

// The labels AnnotateDrawer loaded through useAnnotationLabels("project-1").
const seedLabels = (queryClient) =>
  queryClient.setQueryData(
    ["project-annotations-labels-paginated", "project-1"],
    {
      pages: [
        {
          data: {
            results: [
              { id: "label-a", name: "Quality" },
              { id: "label-b", name: "Tone" },
            ],
          },
        },
      ],
      pageParams: [1],
    },
  );

const renderSave = ({ projectId = "project-1" } = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  seedLabels(queryClient);
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  const invalidateQueries = vi.spyOn(queryClient, "invalidateQueries");
  const onSaved = vi.fn();
  const onWritten = vi.fn();
  const { result } = renderHook(
    () => useSpanAnnotationSave({ projectId, onSaved, onWritten }),
    { wrapper: Wrapper },
  );
  return { result, onSaved, onWritten, invalidateQueries };
};

describe("useSpanAnnotationSave", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.enqueueSnackbar.mockReset();
  });

  it("names the refused labels and keeps the drawer open", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { failed_labels: ["label-b"], success_labels: [] },
      },
    });
    const { result, onSaved } = renderSave();

    act(() => {
      result.current.mutate({
        observation_span_id: "span-1",
        annotation_values: { "label-b": "rude" },
      });
    });

    await waitFor(() =>
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "Could not save annotations for Tone",
        { variant: "error" },
      ),
    );
    expect(mocks.post).toHaveBeenCalledWith("/annotations/values/", {
      observation_span_id: "span-1",
      project_id: "project-1",
      annotation_values: { "label-b": "rude" },
    });
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalledWith(
      "Annotation saved",
      expect.anything(),
    );
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("closes the drawer when every label saved", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { failed_labels: [], success_labels: ["label-a"] },
      },
    });
    const { result, onSaved } = renderSave();

    act(() => {
      result.current.mutate({
        observation_span_id: "span-1",
        annotation_values: { "label-a": "good" },
      });
    });

    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith("Annotation saved", {
      variant: "success",
    });
  });

  it("sends no project when the list has none (user mode)", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { failed_labels: [], success_labels: ["label-a"] },
      },
    });
    const { result, onSaved } = renderSave({ projectId: null });

    act(() => {
      result.current.mutate({
        observation_span_id: "span-1",
        annotation_values: { "label-a": "good" },
      });
    });

    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith("/annotations/values/", {
      observation_span_id: "span-1",
      annotation_values: { "label-a": "good" },
    });
  });

  it("invalidates span annotation queries and calls onWritten on full and partial saves", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { failed_labels: ["label-b"], success_labels: ["label-a"] },
      },
    });
    const { result, onSaved, onWritten, invalidateQueries } = renderSave();

    act(() => {
      result.current.mutate({
        observation_span_id: "span-1",
        annotation_values: { "label-a": "good", "label-b": "rude" },
      });
    });

    await waitFor(() => expect(onWritten).toHaveBeenCalledTimes(1));
    expect(onSaved).not.toHaveBeenCalled();
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["span-annotation", "span-1"],
    });
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["scores", "observation_span", "span-1"],
    });
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["annotation-queues", "for-source"],
    });
  });

  it("does not call onWritten or onSaved when the request fails", async () => {
    mocks.post.mockRejectedValue(new Error("network"));
    const { result, onSaved, onWritten } = renderSave();

    act(() => {
      result.current.mutate({
        observation_span_id: "span-1",
        annotation_values: { "label-a": "good" },
      });
    });

    await waitFor(() =>
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to save annotation",
        { variant: "error" },
      ),
    );
    expect(onWritten).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });
});
