import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import SetupOrganization from "../setup-org";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { email: "owner@example.com", organization_role: "Owner" },
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: true, isSuccess: true }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));

describe("OME-1777 bare /setup-org redirect and unfinished org-name flow", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    localStorage.clear();
    window.history.replaceState({}, "", "/auth/jwt/setup-org");
    mocks.get.mockImplementation((url) => {
      if (url === endpoints.auth.user_onboarding_info) {
        return Promise.resolve({
          data: {
            result: {
              role: "Backend / Platform Engineer / DevOps",
              goals: ["Monitor LLMs and Agents"],
              completed: true,
            },
          },
        });
      }
      if (url === endpoints.auth.create_org) {
        return Promise.resolve({
          data: { result: { org_name: "", results: [] } },
        });
      }
      throw new Error(`Unexpected GET ${url}`);
    });
    mocks.post.mockResolvedValue({
      status: 201,
      data: { result: { created_members: [] } },
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("routes an owner with completed profile and blank org_name on bare /auth/jwt/setup-org directly to step 2 and submits org_name", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <SetupOrganization />
      </QueryClientProvider>,
    );

    // Must advance directly to step 2 (organization name step) instead of staying on step 0
    await waitFor(() => {
      expect(window.location.search).toContain("step=2");
    });

    const orgInput = await screen.findByPlaceholderText(
      /organization|company/i,
    );
    await user.clear(orgInput);
    await user.type(orgInput, "Acme Launch Org");

    const submitBtn = screen.getByRole("button", {
      name: /continue|finish|get started|create/i,
    });
    await waitFor(() => expect(submitBtn).toBeEnabled());
    await user.click(submitBtn);

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith(
        endpoints.settings.teams.inviteMember,
        expect.objectContaining({ org_name: "Acme Launch Org" }),
      );
    });
  });

  it("routes an owner with a pre-filled default email-domain org_name and is_new=true on bare /auth/jwt/setup-org to step 2 with name pre-filled", async () => {
    mocks.get.mockImplementation((url) => {
      if (url === endpoints.auth.user_onboarding_info) {
        return Promise.resolve({
          data: {
            result: {
              role: "Backend / Platform Engineer / DevOps",
              goals: ["Monitor LLMs and Agents"],
              completed: true,
            },
          },
        });
      }
      if (url === endpoints.auth.create_org) {
        return Promise.resolve({
          data: {
            result: {
              org_name: "acme-domain",
              is_new: true,
              results: [],
            },
          },
        });
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    const user = userEvent.setup();
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <SetupOrganization />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(window.location.search).toContain("step=2");
    });

    const orgInput = await screen.findByPlaceholderText(
      /organization|company/i,
    );
    await waitFor(() => expect(orgInput).toHaveValue("acme-domain"));
    await user.clear(orgInput);
    await user.type(orgInput, "Renamed Launch Org");

    const submitBtn = screen.getByRole("button", {
      name: /continue|finish|get started|create/i,
    });
    await waitFor(() => expect(submitBtn).toBeEnabled());
    await user.click(submitBtn);

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith(
        endpoints.settings.teams.inviteMember,
        expect.objectContaining({ org_name: "Renamed Launch Org" }),
      );
    });
  });

  it("registers bare /setup-org redirect to /auth/jwt/setup-org in root router", async () => {
    const fs = await import("node:fs");
    const path = await import("node:path");
    const { fileURLToPath } = await import("node:url");
    const testDir = path.dirname(fileURLToPath(import.meta.url));
    const routerSrc = fs.readFileSync(
      path.resolve(testDir, "../../../../routes/sections/index.jsx"),
      "utf-8",
    );
    expect(paths.auth.jwt.setup_org).toBe("/auth/jwt/setup-org");
    expect(routerSrc).toContain('path: "/setup-org"');
    expect(routerSrc).toContain("paths.auth.jwt.setup_org");
  });
});
