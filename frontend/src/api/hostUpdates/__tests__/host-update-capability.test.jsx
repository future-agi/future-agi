import PropTypes from "prop-types";
import { act, cleanup, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import {
  canReadHostUpdates,
  STATUS_POLL_MS,
  useHostUpdateStatus,
} from "../host-update-status";

const auth = { authenticated: true, user: { id: "admin", org_level: 8 } };
const org = { isReady: true, currentOrganizationId: "org-a" };
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => org,
}));
vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

it.each([
  [{ hostUpdateStatus: false }, false],
  [{}, false],
  [{ hostUpdateStatus: true }, true],
])("requires explicit support for an OSS admin: %j", (capability, allowed) => {
  expect(
    canReadHostUpdates(auth, org, {
      isSuccess: true,
      mode: "oss",
      ...capability,
    }),
  ).toBe(allowed);
});

it.each([
  [{ host_update_status: false }, false],
  [{}, false],
  [{ host_update_status: true }, true],
])(
  "uses the deployment-info capability %j for status reads",
  async (wire, supported) => {
    vi.useFakeTimers();
    const client = new QueryClient();
    client.setQueryData(["deployment-info"], {
      data: { result: { mode: "oss", ...wire } },
    });
    axios.get.mockResolvedValue({ data: {} });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    wrapper.propTypes = { children: PropTypes.node };
    const { result, unmount } = renderHook(
      () => ({
        deployment: useDeploymentMode(),
        status: useHostUpdateStatus(),
      }),
      { wrapper },
    );
    try {
      if (!supported) {
        await act(async () => {
          result.current.status.refresh();
          await vi.advanceTimersByTimeAsync(STATUS_POLL_MS * 2);
        });
      }
      expect(axios.get).toHaveBeenCalledTimes(supported ? 1 : 0);
      expect(result.current.deployment.hostUpdateStatus).toBe(supported);
    } finally {
      unmount();
      client.clear();
    }
  },
);
