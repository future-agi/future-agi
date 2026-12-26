import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import {
  DEMO_GUARDRAILS,
  DEMO_OVERVIEW,
  MockAgGrid,
  renderPage,
} from "../../__tests__/helpers";
import RulesView from "../RulesView";

const { get, post, snack } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  snack: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: snack }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

// Each rule-stats and feedback-summary read waits until the test settles it,
// so the drawer can be opened before, during or after a read.
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

let statsReads;
let feedbackReads;

function answer(url) {
  if (url.endsWith("/gateways/gw-1/config/")) {
    return Promise.resolve({
      data: {
        result: {
          guardrail_pipeline: {
            enabled: true,
            fail_open: false,
            mode: "sequential",
          },
        },
      },
    });
  }
  if (url.includes("org-configs/active")) {
    return Promise.resolve({
      data: { result: { guardrails: structuredClone(DEMO_GUARDRAILS) } },
    });
  }
  if (url.includes("analytics/guardrail-rules")) {
    const read = deferred();
    statsReads.push(read);
    return read.promise;
  }
  if (url.includes("analytics/guardrail-overview")) {
    return Promise.resolve({ data: { result: DEMO_OVERVIEW } });
  }
  if (url.includes("guardrail-feedback/summary")) {
    const read = deferred();
    feedbackReads.push(read);
    return read.promise;
  }
  return Promise.reject(new Error(`unexpected GET ${url}`));
}

const STATS = {
  data: {
    result: {
      rules: [
        {
          rule: "pii-detection",
          trigger_count: 31,
          block_count: 17,
          warn_count: 0,
        },
      ],
    },
  },
};
const FEEDBACK = {
  data: {
    result: [
      { check_name: "pii-detection", total_feedback: 4, correct_rate: 75.0 },
    ],
  },
};
const unavailable = () =>
  Object.assign(new Error("Request failed with status code 503"), {
    response: { status: 503 },
  });

const drawer = () => screen.getByRole("dialog", { name: "PII detection" });
const activity = () =>
  within(drawer()).getByRole("group", { name: "Rule activity, last 7 days" });

async function openPii(user) {
  await user.click(await screen.findByTestId("row-pii-detection"));
  await screen.findByRole("dialog", { name: "PII detection" });
}

describe("Guardrail rules: an open drawer follows the rule's current stats", () => {
  beforeEach(() => {
    statsReads = [];
    feedbackReads = [];
    get.mockReset();
    post.mockReset();
    snack.mockReset();
    get.mockImplementation(answer);
  });

  it("shows Not available and Retry activity when a read pending at open fails", async () => {
    const user = userEvent.setup();
    renderPage(<RulesView gatewayId="gw-1" />);
    await openPii(user);
    expect(within(activity()).getAllByText("Loading…")).toHaveLength(3);

    await waitFor(() => expect(statsReads).toHaveLength(1));
    await waitFor(() => expect(feedbackReads).toHaveLength(1));
    statsReads[0].reject(unavailable());
    feedbackReads[0].resolve(FEEDBACK);

    await waitFor(() =>
      expect(within(activity()).getAllByText("Not available")).toHaveLength(2),
    );
    expect(within(activity()).queryByText("Loading…")).toBeNull();
    expect(within(activity()).getByText("75%")).toBeInTheDocument();
    expect(
      within(activity()).getByRole("button", { name: "Retry activity" }),
    ).toBeInTheDocument();
  });

  it("shows the numbers once Retry activity succeeds in the open drawer", async () => {
    const user = userEvent.setup();
    renderPage(<RulesView gatewayId="gw-1" />);
    await waitFor(() => expect(statsReads).toHaveLength(1));
    await waitFor(() => expect(feedbackReads).toHaveLength(1));
    statsReads[0].reject(unavailable());
    feedbackReads[0].reject(unavailable());
    // The failure has reached the rows before the drawer opens.
    await waitFor(async () =>
      expect(
        within(await screen.findByTestId("row-pii-detection")).getAllByText(
          "Not available",
        ).length,
      ).toBeGreaterThan(0),
    );

    await openPii(user);
    expect(within(activity()).getAllByText("Not available")).toHaveLength(3);
    await user.click(
      within(activity()).getByRole("button", { name: "Retry activity" }),
    );

    await waitFor(() => expect(statsReads).toHaveLength(2));
    await waitFor(() => expect(feedbackReads).toHaveLength(2));
    statsReads[1].resolve(STATS);
    feedbackReads[1].resolve(FEEDBACK);

    await waitFor(() =>
      expect(within(activity()).getByText("31")).toBeInTheDocument(),
    );
    expect(within(activity()).getByText("17")).toBeInTheDocument();
    expect(within(activity()).getByText("75%")).toBeInTheDocument();
    expect(within(activity()).queryByText("Not available")).toBeNull();
    expect(
      within(activity()).queryByRole("button", { name: "Retry activity" }),
    ).toBeNull();
  });

  it("keeps an edited draft when the stats change under the open drawer", async () => {
    const user = userEvent.setup();
    renderPage(<RulesView gatewayId="gw-1" />);
    await openPii(user);
    expect(within(activity()).getAllByText("Loading…")).toHaveLength(3);

    await user.click(within(drawer()).getByLabelText("On"));
    expect(within(drawer()).getByLabelText("Off")).not.toBeChecked();

    await waitFor(() => expect(statsReads).toHaveLength(1));
    await waitFor(() => expect(feedbackReads).toHaveLength(1));
    statsReads[0].resolve(STATS);
    feedbackReads[0].resolve(FEEDBACK);

    await waitFor(() =>
      expect(within(activity()).getByText("31")).toBeInTheDocument(),
    );
    // Same drawer session: the edit is still there, not reset to On.
    expect(within(drawer()).getByLabelText("Off")).not.toBeChecked();
    expect(within(drawer()).queryByLabelText("On")).toBeNull();
  });
});
