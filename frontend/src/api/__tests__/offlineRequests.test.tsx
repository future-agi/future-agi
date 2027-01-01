import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useCreateAgentDefinition } from "src/api/agent-definition/agent-definition-version";
import { useLivekitCheck } from "src/api/agents/livekitCheck";
import {
  useBuildImageWorld,
  useStartAdaptation,
  useStartCustomization,
} from "src/api/harness/startEnvironment";
import { useMatchingRowIds } from "src/api/simulate-environments/evidenceDatasets";
import { useCountObserveRows } from "src/api/simulate-environments/evidenceReview";
import { useReviewImageWorld } from "src/api/simulate-environments/imageWorlds";
import axios from "src/utils/axios";

const ID = "00000000-0000-4000-8000-000000000001";

const render = <T,>(hook: () => T) => {
  const client = new QueryClient();
  return renderHook(hook, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  }).result;
};

// Each starts the request its screen sends and says how it ended.
const requests: [string, () => { start: () => void; failed: () => boolean }][] =
  [
    [
      "start with a ready environment",
      () => {
        const result = render(useStartAdaptation);
        return {
          start: () =>
            result.current.mutate({
              suite_id: ID,
              agent_version_id: ID,
              name: "Copy",
              idempotency_key: "key",
              pairing: {},
              mode: "run",
            }),
          failed: () => result.current.isError,
        };
      },
    ],
    [
      "customize a ready environment",
      () => {
        const result = render(useStartCustomization);
        return {
          start: () =>
            result.current.mutate({
              suite_id: ID,
              name: "Copy",
              change: "Add a refund case",
              idempotency_key: "key",
            }),
          failed: () => result.current.isError,
        };
      },
    ],
    [
      "build from a container image",
      () => {
        const result = render(useBuildImageWorld);
        return {
          start: () => result.current.mutate({ id: ID }),
          failed: () => result.current.isError,
        };
      },
    ],
    [
      "review a container image",
      () => {
        const result = render(useReviewImageWorld);
        return {
          start: () =>
            result.current.mutate({ id: ID, section: "tools", approved: true }),
          failed: () => result.current.isError,
        };
      },
    ],
    [
      "select every matching dataset row",
      () => {
        const result = render(useMatchingRowIds);
        return {
          start: () =>
            result.current.mutate({ datasetId: ID, search: "", cap: 10 }),
          failed: () => result.current.isError,
        };
      },
    ],
    [
      "count matching Observe rows",
      () => {
        const result = render(useCountObserveRows);
        return {
          start: () =>
            result.current.mutate({ kind: "call", projectId: ID, filters: [] }),
          failed: () => result.current.isError,
        };
      },
    ],
    [
      "check LiveKit credentials",
      () => {
        const result = render(() =>
          useLivekitCheck({ livekitUrl: "wss://livekit.example.test" }),
        );
        return {
          start: () => result.current.run(),
          failed: () => result.current.status === "invalid",
        };
      },
    ],
    [
      "create an agent",
      () => {
        const result = render(() =>
          useCreateAgentDefinition({ networkMode: "always" }),
        );
        return {
          start: () => result.current.mutate({} as never),
          failed: () => result.current.isError,
        };
      },
    ],
  ];

describe("requests made while offline", () => {
  beforeEach(() => {
    const offline = new Error("Network Error");
    vi.spyOn(axios, "get").mockRejectedValue(offline);
    vi.spyOn(axios, "post").mockRejectedValue(offline);
    onlineManager.setOnline(false);
  });

  afterEach(() => {
    onlineManager.setOnline(true);
    vi.restoreAllMocks();
  });

  it.each(requests)("%s fails at once", async (_name, prepare) => {
    const { start, failed } = prepare();

    act(() => start());

    await waitFor(() => expect(failed()).toBe(true));
  });
});
