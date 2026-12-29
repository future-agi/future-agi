import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: http,
}));

import {
  useHarnessScenarios,
  useScenarioCoverage,
} from "src/api/simulate-environments/scenariosHooks";
import {
  useDrafts,
  useEnvironmentVersions,
  useSaveDrafts,
} from "src/api/simulate-environments/versions";
import { STAGE_MS, VALIDATE_MS } from "../../design/designBuild";
import { saveDesignDrafts } from "../../design/designEnvironment";
import { useDesignDraftStore } from "../../design/useDesignDraftStore";
import { useEnvironmentsStore } from "../../store/useEnvironmentsStore";
import useWorkspaceEnvironment from "../useWorkspaceEnvironment";

let client: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

const finishedDesign = (): string => {
  const store = useDesignDraftStore.getState();
  const id = store.createDesignDraft({
    description: "A customer asks for a refund on a late order.",
  });
  const startedAt = Date.now() - 4 * STAGE_MS - VALIDATE_MS;
  const now = vi.spyOn(Date, "now").mockReturnValue(startedAt);
  store.startDesignBuild(id);
  now.mockRestore();
  return id;
};

const savedVersions = (data: unknown) =>
  (data as { environment: object[] } | undefined)?.environment;

const expectNoRequest = () => {
  expect(http.get).not.toHaveBeenCalled();
  expect(http.post).not.toHaveBeenCalled();
};

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  http.get.mockReset().mockResolvedValue({ data: {} });
  http.post.mockReset().mockResolvedValue({ data: {} });
  useDesignDraftStore.getState().reset();
  useEnvironmentsStore.getState().reset();
});

describe("useWorkspaceEnvironment", () => {
  it("opens a record only this browser holds, without a request", async () => {
    useEnvironmentsStore
      .getState()
      .adoptEnvironment({ id: "env-local", name: "My build" }, 1);
    const { result } = renderHook(() => useWorkspaceEnvironment("env-local"), {
      wrapper,
    });

    await waitFor(() => expect(result.current.source).toBe("client"));
    expect(result.current.env).toMatchObject({
      id: "env-local",
      name: "My build",
    });
    expectNoRequest();
  });

  it("answers a design's panels from its draft, without a request", async () => {
    const id = finishedDesign();
    const { result } = renderHook(
      () => ({
        workspace: useWorkspaceEnvironment(id),
        versions: useEnvironmentVersions(id),
        drafts: useDrafts(id),
        scenarios: useHarnessScenarios({
          jobId: id,
          groupBy: "",
          ordering: "",
        }),
        coverage: useScenarioCoverage(id),
      }),
      { wrapper },
    );

    expect(result.current.workspace).toMatchObject({
      source: "client",
      notFound: false,
    });
    await waitFor(() => {
      expect(savedVersions(result.current.versions.data)).toEqual([]);
      expect(result.current.drafts.data?.any).toBeTruthy();
      expect(result.current.scenarios.data?.rows.length).toBeGreaterThan(0);
      expect(result.current.coverage.isSuccess).toBe(true);
    });
    expect(useEnvironmentsStore.getState().byEnv).toHaveProperty([
      id,
      "scenarios",
    ]);
    expectNoRequest();
  });

  it("saves a design's changes in its draft and shows them as v1", async () => {
    const id = finishedDesign();
    const { result } = renderHook(
      () => ({
        workspace: useWorkspaceEnvironment(id),
        versions: useEnvironmentVersions(id),
        save: useSaveDrafts(id, {
          saveDesign: (name: string) => saveDesignDrafts(id, name),
        }),
      }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.versions.isSuccess).toBe(true));

    const save = result.current.save.mutateAsync as unknown as (body: {
      drafts: object[];
      name: string;
    }) => Promise<unknown>;
    await act(async () => {
      await save({ drafts: [], name: "First" });
    });

    await waitFor(() =>
      expect(savedVersions(result.current.versions.data)?.[0]).toMatchObject({
        label: "v1",
      }),
    );
    expectNoRequest();
  });
});
