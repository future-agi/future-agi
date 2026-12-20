import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("mixpanel-browser", () => ({
  default: {
    init: vi.fn(),
    track: vi.fn(),
    get_config: vi.fn(),
    set_config: vi.fn(),
    stop_session_recording: vi.fn(),
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: { project: { createMonitor: "/tracer/monitor/" } },
}));

import { enqueueSnackbar } from "notistack";
import { useCreateAlertMutation } from "../useCreateAlertMutation";

const DEFAULTS = {
  critical_threshold_value: 400,
  warning_threshold_value: 300,
  notification_emails: [],
};
const TYPED = {
  critical_threshold_value: 90,
  warning_threshold_value: 70,
  notification_emails: ["ops@example.com"],
};

// The create drawer keeps its content mounted while it slides away, so the
// form stays on screen for a moment after the close is requested.
const EXIT_MS = 40;

const seen = [];
let submit;

function Harness() {
  const [mounted, setMounted] = useState(true);
  const { watch, reset } = useForm({ defaultValues: TYPED });
  const values = watch();
  if (mounted) seen.push({ ...values });

  const { mutate } = useCreateAlertMutation({
    metricType: "count_of_errors",
    reset: () => reset(DEFAULTS),
    handleClose: () => setTimeout(() => setMounted(false), EXIT_MS),
  });
  submit = () => mutate(TYPED);
  return mounted ? <div data-testid="open-modal" /> : null;
}

describe("creating an alert", () => {
  it("never shows the default threshold values or empty emails while the modal is still open", async () => {
    mocks.post.mockResolvedValue({ data: { id: "alert-1" } });
    const client = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const { queryByTestId } = render(<Harness />, { wrapper: Wrapper });

    await act(async () => {
      submit();
    });
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    await waitFor(() => expect(queryByTestId("open-modal")).toBeNull());

    expect(seen.length).toBeGreaterThan(0);
    for (const snapshot of seen) expect(snapshot).toEqual(TYPED);
  });
});
