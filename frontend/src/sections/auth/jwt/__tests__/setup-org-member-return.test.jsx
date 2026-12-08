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

const mocks = vi.hoisted(() => {
  return {
    get: vi.fn(),
    post: vi.fn(),
    enqueueSnackbar: vi.fn(),
    posthog: { capture: vi.fn() },
    mode: { isOSS: false, isSuccess: true },
  };
});

vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  trackPostHogEvent: mocks.posthog.capture,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { email: "member@example.test", organization_role: "Member" },
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: mocks.mode.isOSS,
    isSuccess: mocks.mode.isSuccess,
  }),
}));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));

const listedRole = "Backend / Platform Engineer / DevOps";
const goal = "Monitor LLMs and Agents";

// Saving the profile ends in a full page load (window.location.href = ...),
// which jsdom cannot perform. A plain object stands in for window.location
// and records every href assignment.
let assigned;

function stubLocation() {
  assigned = [];
  const { origin, protocol, host, hostname, port, pathname, search, hash } =
    window.location;
  vi.stubGlobal("location", {
    origin,
    protocol,
    host,
    hostname,
    port,
    pathname,
    search,
    hash,
    get href() {
      return `${origin}${pathname}${search}${hash}`;
    },
    set href(value) {
      assigned.push(value);
    },
    assign: (value) => assigned.push(value),
    replace: (value) => assigned.push(value),
  });
}

async function saveProfile() {
  const user = userEvent.setup();
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  render(
    <QueryClientProvider client={client}>
      <SetupOrganization />
    </QueryClientProvider>,
  );
  await screen.findByPlaceholderText("Tell us about your role");
  await user.click(screen.getByText(listedRole));
  // This step moves through the router, so the location stub comes after it.
  await user.click(
    screen.getByRole("button", { name: "Continue", exact: true }),
  );
  await user.click(screen.getByText(goal));
  stubLocation();
  await user.click(
    screen.getByRole("button", { name: "Continue", exact: true }),
  );
  await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(assigned).toHaveLength(1));
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  mocks.mode.isOSS = false;
  mocks.mode.isSuccess = true;
  window.history.replaceState({}, "", "/auth/jwt/setup-org");
  mocks.get.mockImplementation(async (url) => {
    if (url === endpoints.auth.user_onboarding_info) {
      return { data: { result: { role: "", goals: [], completed: false } } };
    }
    return { data: { result: { org_name: "", results: [] } } };
  });
  mocks.post.mockImplementation(async (_url, payload) => ({
    data: { result: { message: "saved", data: payload } },
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("invited member profile save return path", () => {
  it("drops a stored Falcon AI page on self-hosted", async () => {
    mocks.mode.isOSS = true;
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");

    await saveProfile();

    expect(assigned).toEqual([paths.dashboard.develop]);
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(localStorage.getItem("initial-render")).toBeNull();
  });

  it("drops a stored value that leaves the app", async () => {
    localStorage.setItem("redirectUrl", "/\\other.example");

    await saveProfile();

    expect(assigned).toEqual([paths.dashboard.develop]);
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(localStorage.getItem("initial-render")).toBeNull();
  });

  it("returns to a stored in-app page", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/settings/members");

    await saveProfile();

    expect(assigned).toEqual(["/dashboard/settings/members"]);
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(localStorage.getItem("initial-render")).toBe("done");
  });
});
