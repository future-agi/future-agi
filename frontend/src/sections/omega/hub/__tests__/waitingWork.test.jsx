import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";

import meMaintainer from "../__fixtures__/me-maintainer.json";
import HubPublishersReviewPage from "../HubPublishersReviewPage";
import HubReportsPage from "../HubReportsPage";
import HubReviewQueuePage from "../HubReviewQueuePage";
import { PublisherProfile } from "../components/PublisherSettings";
import { openWorkText } from "../lib/openWork";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// Reports and verification requests are seen from every review page, stay
// until somebody decides, and can be turned down or put right.

const REVIEW = "/omega-hub/v1/review";
const report = (id, extra = {}) => ({
  id,
  entry: "maker/entry",
  version: null,
  reason: "broken",
  details: "It stops at the first step every time.",
  reporter: "carol@example.test",
  status: "open",
  createdAt: "2026-12-20T10:00:00Z",
  resolution: null,
  publisherAskedAt: null,
  ...extra,
});
const asking = {
  handle: "maker",
  displayName: "Maker",
  tier: "community",
  suspended: false,
  verificationRequested: true,
  verificationRequest: "See my site.",
};
const posts = () => calls.filter((call) => call.method === "post");

function serve({ reports = [], publishers = [], extra = [] } = {}) {
  respond([
    ["get", "/api/capabilities/", capabilitiesAnswer({ parts: [] })],
    ["get", "/omega-hub/v1/me", meMaintainer],
    ["get", `${REVIEW}/queue`, { count: 0, results: [] }],
    [
      "get",
      `${REVIEW}/reports`,
      typeof reports === "function" ? reports : () => reports,
    ],
    ["get", `${REVIEW}/publishers`, () => [...publishers]],
    ...extra,
  ]);
}

beforeEach(() => vi.stubEnv("VITE_OMEGA_CONSOLE", "1"));
afterEach(() => vi.unstubAllEnvs());

describe("Open work on the review pages", () => {
  it("the tabs carry the numbers, and an empty queue names what is still open", async () => {
    serve({
      reports: [report("r1"), report("r2"), report("r3")],
      publishers: [asking],
    });
    renderAt(<HubReviewQueuePage />, { at: "/dashboard/hub/review" });
    expect(
      await screen.findByText(
        /Still open on the other tabs: 3 reports and 1 verification request\./,
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Reports 3" })).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Publishers 1" }),
    ).toBeInTheDocument();
  });

  it("with nothing open there is no number and the old sentence", async () => {
    serve();
    renderAt(<HubReviewQueuePage />, { at: "/dashboard/hub/review" });
    expect(
      await screen.findByText(
        "Every submission that passed its checks has a decision.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Reports" })).toBeInTheDocument();
  });

  it("counts read as words", () => {
    expect(openWorkText({})).toBe("");
    expect(openWorkText({ reports: 1, requests: 0 })).toBe("1 report");
    expect(openWorkText({ reports: 0, requests: 2 })).toBe(
      "2 verification requests",
    );
  });
});

describe("Ask the publisher", () => {
  it("leaves the report open, says when, and empties the form", async () => {
    let asked = null;
    serve({
      reports: () => [report("r1", { publisherAskedAt: asked })],
      extra: [
        [
          "post",
          `${REVIEW}/reports/r1/resolve`,
          () => {
            asked = "2026-12-23T12:00:00Z";
            return { id: "r1", status: "open", resolution: "" };
          },
        ],
      ],
    });
    renderAt(<HubReportsPage />, { at: "/dashboard/hub/review/reports" });
    const row = await screen.findByTestId("hub-report-row");
    expect(within(row).queryByTestId("hub-report-asked")).toBeNull();
    fireEvent.mouseDown(within(row).getByLabelText("Action"));
    fireEvent.click(screen.getByRole("option", { name: "Ask the publisher" }));
    fireEvent.change(within(row).getByLabelText("Message to the publisher"), {
      target: { value: "Does it still stop?" },
    });
    fireEvent.click(within(row).getByRole("button", { name: "Ask publisher" }));
    expect(await screen.findByTestId("hub-report-asked")).toHaveTextContent(
      "The report stays open until you choose an outcome.",
    );
    expect(posts()[0].data).toEqual({
      action: "ask_publisher",
      note: "Does it still stop?",
    });
    const note = within(screen.getByTestId("hub-report-row")).getByLabelText(
      "Note (private)",
    );
    expect(note).toHaveValue("");
    expect(screen.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
  });
});

describe("A verification request", () => {
  it("can be declined with a message", async () => {
    const publishers = [asking];
    serve({
      publishers,
      extra: [
        [
          "post",
          `${REVIEW}/publishers/maker/unverify`,
          () => {
            publishers.length = 0;
            return { ...asking, verificationRequested: false };
          },
        ],
      ],
    });
    renderAt(<HubPublishersReviewPage />);
    const row = await screen.findByTestId("hub-publisher-review-row");
    const decline = within(row).getByRole("button", { name: "Decline" });
    expect(decline).toBeDisabled();
    fireEvent.change(within(row).getByLabelText("Message to the publisher"), {
      target: { value: "The page does not name this handle." },
    });
    fireEvent.click(decline);
    expect(
      await screen.findByText("No verification requests"),
    ).toBeInTheDocument();
    expect(posts()[0].data).toEqual({
      note: "The page does not name this handle.",
    });
  });

  it("offers no Decline where nobody asked", async () => {
    serve({ publishers: [{ ...asking, verificationRequest: null }] });
    renderAt(<HubPublishersReviewPage />);
    const row = await screen.findByTestId("hub-publisher-review-row");
    expect(
      within(row).getByRole("button", { name: "Verify" }),
    ).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: "Decline" })).toBeNull();
  });

  it("can be put right by the publisher while it waits", async () => {
    respond([
      ["post", "/omega-hub/v1/publishers/maker/verification-request", asking],
    ]);
    renderAt(<PublisherProfile publisher={asking} />);
    expect(
      screen.getByText(/Requested\. A maintainer will verify or decline it\./),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Change the evidence" }),
    );
    fireEvent.change(screen.getByLabelText("Evidence"), {
      target: { value: "https://maker.example.test/about" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Send the new evidence" }),
    );
    expect(
      await screen.findByText(/The new evidence was sent/),
    ).toBeInTheDocument();
    expect(posts()[0].data).toEqual({
      evidence: "https://maker.example.test/about",
    });
    await waitFor(() => expect(screen.queryByLabelText("Evidence")).toBeNull());
  });
});
