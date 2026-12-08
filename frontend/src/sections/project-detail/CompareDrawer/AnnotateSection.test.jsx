import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AnnotateSection from "./AnnotateSection";

const mocks = vi.hoisted(() => ({ post: vi.fn(), enqueueSnackbar: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: { project: { addAnnotationValues: () => "/annotations/" } },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: mocks.enqueueSnackbar }));
vi.mock("src/utils/Mixpanel", () => ({ Events: {}, trackEvent: vi.fn() }));
vi.mock("react-router", () => ({ useParams: () => ({ projectId: "p1" }) }));
vi.mock("src/components/traceDetailDrawer/add-annotations-drawer", () => ({
  default: () => null,
}));
vi.mock("../ProjectDetailComponents", () => ({
  // eslint-disable-next-line react/prop-types -- test stub
  OutlinedButton: ({ children }) => <button type="button">{children}</button>,
}));
vi.mock(
  "src/sections/develop-detail/Annotations/CreateEditLabel/common",
  () => ({ transformLabelObject: (label) => label }),
);
vi.mock(
  "src/sections/develop-detail/Annotations/CreateEditLabel/AnnotationFieldWrapper",
  async () => {
    const { Controller } = await import("react-hook-form");
    return {
      default: ({ control, fieldName, labelName }) => (
        <Controller
          control={control}
          name={fieldName}
          render={({ field }) => (
            <input
              aria-label={labelName}
              value={field.value ?? ""}
              onChange={field.onChange}
            />
          )}
        />
      ),
    };
  },
);

const LABELS = [
  { id: "label-a", name: "Quality" },
  { id: "label-b", name: "Tone" },
];

const annotate = (value) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AnnotateSection annotationLabels={LABELS} traceId="trace-1" />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByLabelText("Tone"), { target: { value } });
};

describe("AnnotateSection save feedback", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.enqueueSnackbar.mockReset();
  });

  it("reports labels that the save reply lists as failed", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { failed_labels: ["label-b"], success_labels: [] },
      },
    });
    annotate("rude");

    await waitFor(
      () =>
        expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
          "Could not save annotations for Tone",
          { variant: "error" },
        ),
      { timeout: 3000 },
    );
    expect(mocks.post).toHaveBeenCalledWith("/annotations/", {
      trace_id: "trace-1",
      annotation_values: { "label-b": "rude" },
    });
  });

  it("reports a rejected request", async () => {
    mocks.post.mockRejectedValue(new Error("400"));
    annotate("rude");

    await waitFor(
      () =>
        expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
          "Failed to save annotation",
          { variant: "error" },
        ),
      { timeout: 3000 },
    );
  });
});
