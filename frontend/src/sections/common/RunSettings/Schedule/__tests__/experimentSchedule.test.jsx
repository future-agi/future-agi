// The Schedule control in an experiment's run settings.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const get = vi.fn();
const put = vi.fn();
let auth = { role: "Owner", user: { organization_role: "Owner" } };

vi.mock("src/utils/axios", () => ({
  default: { get: (...a) => get(...a), put: (...a) => put(...a) },
  endpoints: {
    develop: {
      experiment: {
        schedule: (id) => `/model-hub/experiments/v2/${id}/schedule/`,
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

const { default: ExperimentSchedule } = await import("../ExperimentSchedule");

const OFF = {
  frequency: "off",
  time: "09:00",
  weekday: 0,
  timezone: "UTC",
  threshold: 0,
  notification_emails: [],
  webhook_url: null,
  next_run_at: null,
  last_run_at: null,
};
const reply = (result) => ({ data: { status: true, result } });
const URL = "/model-hub/experiments/v2/exp1/schedule/";

const mountIt = () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ExperimentSchedule experimentId="exp1" />
    </QueryClientProvider>,
  );
};
const choose = async (value) => {
  const sel = await screen.findByLabelText("Repeat");
  fireEvent.change(sel, { target: { value } });
};

beforeEach(() => {
  auth = { role: "Owner", user: { organization_role: "Owner" } };
  get.mockReset().mockResolvedValue(reply(OFF));
  put.mockReset();
});
afterEach(cleanup);

describe("ExperimentSchedule", () => {
  it("shows Off by default with no next run", async () => {
    mountIt();
    const sel = await screen.findByLabelText("Repeat");
    expect(sel.value).toBe("off");
    expect(screen.queryByTestId("schedule-next-run")).toBeNull();
    expect(screen.queryByLabelText("Time")).toBeNull();
    expect(get).toHaveBeenCalledWith(URL);
  });

  it("daily reveals time, threshold, emails and webhook but no weekday", async () => {
    mountIt();
    await choose("daily");
    expect(screen.getByLabelText("Time")).toBeTruthy();
    expect(
      screen.getByLabelText("Alert above this many regressions"),
    ).toBeTruthy();
    expect(screen.getByLabelText("Alert emails")).toBeTruthy();
    expect(screen.getByLabelText("Webhook URL")).toBeTruthy();
    expect(
      screen
        .getByLabelText("Webhook URL")
        .closest("[data-sentry-block].ph-no-capture"),
    ).not.toBeNull();
    expect(screen.queryByLabelText("Day of week")).toBeNull();
  });

  it("weekly also reveals the weekday", async () => {
    mountIt();
    await choose("weekly");
    expect(screen.getByLabelText("Day of week")).toBeTruthy();
    expect(screen.getByLabelText("Time")).toBeTruthy();
  });

  it("saves the contract body and shows the next run from the response", async () => {
    put.mockResolvedValue(
      reply({
        ...OFF,
        frequency: "weekly",
        time: "07:30",
        weekday: 2,
        threshold: 3,
        notification_emails: ["a@x.com", "b@x.com"],
        webhook_url: "https://hooks.example.com/h",
        next_run_at: "2030-01-02T07:30:00+00:00",
      }),
    );
    mountIt();
    await choose("weekly");
    fireEvent.change(screen.getByLabelText("Day of week"), {
      target: { value: "2" },
    });
    fireEvent.change(screen.getByLabelText("Time"), {
      target: { value: "07:30" },
    });
    fireEvent.change(
      screen.getByLabelText("Alert above this many regressions"),
      {
        target: { value: "3" },
      },
    );
    fireEvent.change(screen.getByLabelText("Alert emails"), {
      target: { value: "a@x.com, b@x.com" },
    });
    fireEvent.change(screen.getByLabelText("Webhook URL"), {
      target: { value: "https://hooks.example.com/h" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put).toHaveBeenCalledWith(URL, {
      frequency: "weekly",
      time: "07:30",
      weekday: 2,
      timezone: "UTC",
      threshold: 3,
      notification_emails: ["a@x.com", "b@x.com"],
      webhook_url: "https://hooks.example.com/h",
    });
    const next = await screen.findByTestId("schedule-next-run");
    // The time above is in the schedule's zone, this one in the reader's.
    expect(next.textContent).toMatch(/^Next run .*2030.*\(your time\)$/);
  });

  it("names no next run when the server sends none", async () => {
    get.mockResolvedValue(reply({ ...OFF, frequency: "daily" }));
    mountIt();
    const next = await screen.findByTestId("schedule-next-run");
    expect(next.textContent).toBe(
      "No next run: this schedule can't start now. Save it again to see why.",
    );
  });

  it("says why the server refuses to schedule the experiment", async () => {
    // CREATOR_WITHOUT_ACCESS in the error body of GeneralMethods.bad_request.
    const why =
      "Scheduled runs start in the name of the person who created the experiment, and that person can no longer edit here. Duplicate the experiment and schedule your copy.";
    put.mockRejectedValue({
      status: false,
      type: "validation_error",
      code: "invalid",
      detail: why,
      message: why,
      error: why,
      result: why,
      statusCode: 400,
    });
    mountIt();
    await choose("daily");
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    expect((await screen.findByRole("alert")).textContent).toBe(why);
  });

  it("switching to Off saves frequency off and the next run line disappears", async () => {
    get.mockResolvedValue(
      reply({
        ...OFF,
        frequency: "daily",
        next_run_at: "2030-01-02T09:00:00+00:00",
      }),
    );
    put.mockResolvedValue(reply(OFF));
    mountIt();
    expect(await screen.findByTestId("schedule-next-run")).toBeTruthy();
    await choose("off");
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put.mock.calls[0][1].frequency).toBe("off");
    await waitFor(() =>
      expect(screen.queryByTestId("schedule-next-run")).toBeNull(),
    );
  });

  it("shows an inline message on a 403", async () => {
    // What src/utils/axios.js rejects with: the error body and `statusCode`.
    const denied = "Write access denied to this workspace";
    put.mockRejectedValue({
      status: false,
      type: "permission_error",
      code: "permission_denied",
      detail: denied,
      message: denied,
      result: denied,
      statusCode: 403,
    });
    mountIt();
    await choose("daily");
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/owners and admins/i);
  });

  it("does not blame the role when the workspace is gone", async () => {
    // authentication.py's workspace_unavailable, as axios.js marks it.
    const denied = "Access denied to this workspace";
    put.mockRejectedValue({
      status: false,
      type: "permission_error",
      code: "workspace_unavailable",
      detail: denied,
      message: denied,
      result: denied,
      statusCode: 403,
      handledBy: "workspace-recovery",
    });
    mountIt();
    await choose("daily");
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe("Your workspace changed. Try again.");
  });

  it("is read-only with a reason for users who cannot edit", async () => {
    auth = { role: "workspace_member", user: { organization_role: "Member" } };
    get.mockResolvedValue(reply({ ...OFF, frequency: "daily" }));
    mountIt();
    const sel = await screen.findByLabelText("Repeat");
    expect(sel.disabled).toBe(true);
    expect(screen.getByLabelText("Time").disabled).toBe(true);
    expect(screen.queryByRole("button", { name: "Save schedule" })).toBeNull();
    expect(screen.getByTestId("schedule-read-only-reason").textContent).toMatch(
      /owners and admins/i,
    );
  });
});
