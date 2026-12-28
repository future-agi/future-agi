import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AdmissionCapEditor from "./AdmissionCapEditor";
import { createFakeBackend } from "./testing/serverFake";

// The organization admission policy panel when its read fails: a plain
// sentence and one Try again action, no internal wording.
const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
      orgConfig: {
        active: "/agentcc/org-configs/active/",
        create: "/agentcc/org-configs/",
      },
      apiKeys: "/agentcc/api-keys/",
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));

const config = (organization) => ({
  organization,
  version: 3,
  budgets: {
    enabled: true,
    admission_caps_enabled: false,
    policy_revision: 5,
  },
  routing: {},
});

let queryClient;
beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  get.mockReset();
  post.mockReset();
});

function panel() {
  return render(
    <QueryClientProvider client={queryClient}>
      <AdmissionCapEditor gatewayId="gw-1" />
    </QueryClientProvider>,
  );
}

describe("admission policy panel error state", () => {
  it("says a policy for another organization in plain words, with Try again", async () => {
    const wrong = createFakeBackend({ config: config("org-b") });
    get.mockImplementation(wrong.get);
    panel();
    const error = await screen.findByTestId("admission-error");
    expect(error).toHaveTextContent(
      "Couldn't load the admission policy. Check the selected organization",
    );
    expect(error.textContent).not.toMatch(/mismatch|Policy could not/i);
    expect(
      screen.queryByRole("button", { name: "Reload admission policy" }),
    ).toBeNull();
    expect(screen.getAllByRole("button", { name: "Try again" })).toHaveLength(
      1,
    );

    const right = createFakeBackend({ config: config("org-a") });
    get.mockImplementation(right.get);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByTestId("admission-policy-current"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("admission-error")).toBeNull();
  });

  it("a failed read says so plainly and offers Try again", async () => {
    get.mockRejectedValue({
      statusCode: 503,
      code: "upstream_unavailable",
      message: "Unavailable",
    });
    panel();
    const error = await screen.findByTestId("admission-error");
    expect(error).toHaveTextContent(
      "Couldn't load the admission policy. Check the selected organization",
    );
    expect(error.textContent).not.toMatch(/upstream_unavailable/);
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });
});
