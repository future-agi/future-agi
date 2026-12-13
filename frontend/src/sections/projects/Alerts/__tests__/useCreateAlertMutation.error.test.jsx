import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

import axios from "src/utils/axios";
import {
  applyAlertServerError,
  useCreateAlertMutation,
} from "../useCreateAlertMutation";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: { createAlertConfirmed: "createAlertConfirmed" },
  PropertyName: { formFields: "formFields" },
}));

describe("applyAlertServerError & useCreateAlertMutation onError (OME-1810)", () => {
  it("maps 400 serializer.errors fields to setError and clears banner", () => {
    const setError = vi.fn();
    const setServerError = vi.fn();

    applyAlertServerError(
      {
        statusCode: 400,
        result: {
          name: ["An alert with this name already exists."],
          metric_type: ["Invalid metric type."],
        },
      },
      { setError, setServerError },
    );

    expect(setError).toHaveBeenCalledWith("name", {
      type: "server",
      message: "An alert with this name already exists.",
    });
    expect(setError).toHaveBeenCalledWith("metric_type", {
      type: "server",
      message: "Invalid metric type.",
    });
    expect(setServerError).toHaveBeenCalledWith(null);
  });

  it("shows non-400 server errors in the persistent in-form banner", () => {
    const setError = vi.fn();
    const setServerError = vi.fn();

    applyAlertServerError(
      {
        statusCode: 500,
        message: "Failed to create alert. Please try again.",
      },
      { setError, setServerError },
    );

    expect(setError).not.toHaveBeenCalled();
    expect(setServerError).toHaveBeenCalledWith(
      "Failed to create alert. Please try again.",
    );
  });

  it("invokes onErrorCallback when axios.post rejects", async () => {
    const rejection = {
      statusCode: 400,
      result: { warning_threshold_value: ["Must be a positive number."] },
    };
    const postSpy = vi.spyOn(axios, "post").mockRejectedValueOnce(rejection);
    const setError = vi.fn();
    const setServerError = vi.fn();

    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(
      () =>
        useCreateAlertMutation({
          metricType: "derived_metric",
          onErrorCallback: (err) =>
            applyAlertServerError(err, { setError, setServerError }),
        }),
      { wrapper },
    );

    await act(async () => {
      try {
        await result.current.mutateAsync({ name: "Latency Alert" });
      } catch {
        // expected rejection
      }
    });

    expect(setError).toHaveBeenCalledWith("warning_threshold_value", {
      type: "server",
      message: "Must be a positive number.",
    });
    postSpy.mockRestore();
  });
});
