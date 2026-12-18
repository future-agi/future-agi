import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    integrations: {
      slack: { install: "/integrations/slack/install/" },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import { useStartSlackInstall } from "../index";

const INSTALL_PATH = "/integrations/slack/install/";
const CONNECTION_ID = "9d7081aa-9fb9-4b4b-8cba-596e6ed9a811";

function setup() {
  const queryClient = new QueryClient();
  function Wrapper({ children }) {
    return React.createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return { Wrapper };
}

describe("Slack install", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.post.mockResolvedValue({
      data: {
        result: { authorization_url: "https://slack.test/oauth/v2/authorize" },
      },
    });
  });

  it.each([
    ["a reconnect", CONNECTION_ID, { connection_id: CONNECTION_ID }],
    ["a new install", undefined, {}],
  ])(
    "sends credentials on %s so the browser keeps the binding cookie",
    async (_kind, connectionId, body) => {
      const { Wrapper } = setup();
      const { result } = renderHook(() => useStartSlackInstall(), {
        wrapper: Wrapper,
      });

      await act(async () => {
        await result.current.mutateAsync(connectionId);
      });

      expect(mocks.post).toHaveBeenCalledTimes(1);
      expect(mocks.post).toHaveBeenCalledWith(
        INSTALL_PATH,
        body,
        expect.objectContaining({ withCredentials: true }),
      );
    },
  );
});
