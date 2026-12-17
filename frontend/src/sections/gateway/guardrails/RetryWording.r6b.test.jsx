import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderPage } from "./__tests__/helpers";
import GuardrailAnalyticsTab from "./GuardrailAnalyticsTab";
import FeedbackSummaryCard from "./FeedbackSummaryCard";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));

beforeEach(() => {
  get.mockReset();
  get.mockRejectedValue(new Error("down"));
});

describe("guardrail error states say Try again", () => {
  it("analytics, when every panel fails", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    expect(
      await screen.findByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
  });

  it("feedback summary, when it fails", async () => {
    renderPage(<FeedbackSummaryCard />);
    expect(
      await screen.findByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
  });
});
