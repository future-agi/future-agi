import React from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { CAPABILITY, useFeatureLocked } from "../useCapabilities";

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

const read = async (displayMode, featureId) => {
  axios.get.mockResolvedValue({
    data: {
      display_mode: displayMode,
      features: {
        turing_models: { allowed: true, reason_code: null },
        jev_models: { allowed: true, reason_code: null },
      },
    },
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  wrapper.propTypes = { children: PropTypes.node };
  const { result } = renderHook(() => useFeatureLocked(featureId), { wrapper });
  await waitFor(() => expect(result.current.isLoading).toBe(false));
  return result.current;
};

// Turing runs on Future AGI's managed service. A self-hosted install without
// a license cannot reach it: a test on Turing Large answered 402 there while
// the eval forms still preselected it.
describe("Turing models on an install without a license", () => {
  beforeEach(() => vi.clearAllMocks());

  it.each(["oss", "oss_locked"])(
    "are locked in display mode %s",
    async (mode) => {
      expect(await read(mode, CAPABILITY.TURING_MODELS)).toMatchObject({
        locked: true,
        reasonCode: "LICENSE_MISSING",
      });
    },
  );

  it.each(["enterprise", "cloud"])(
    "follow the server's answer in %s",
    async (mode) => {
      expect((await read(mode, CAPABILITY.TURING_MODELS)).locked).toBe(false);
    },
  );

  it("leaves models that need no license alone", async () => {
    expect((await read("oss", CAPABILITY.JEV_MODELS)).locked).toBe(false);
  });
});
