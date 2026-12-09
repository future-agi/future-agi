import React from "react";
import PropTypes from "prop-types";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  configs: null,
  matrix: null,
  notify: vi.fn(),
}));

// Retain the real URL builders, mutations, draft derivation and store. Only
// unrelated read fixtures and the transport boundary are substituted.
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get, post: h.post },
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => h.configs,
  useMatrix: () => h.matrix,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/model/model", () => ({
  modelCatalogQuery: () => ({
    queryKey: ["iteration-test-models"],
    queryFn: async () => ({ results: [] }),
  }),
}));
vi.mock("src/components/iconify", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function Icon(props, ref) {
      return <span {...props} ref={ref} />;
    }),
  };
});
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: h.notify,
  closeSnackbar: vi.fn(),
}));

import IterateDock from "../IterateDock";
import { resetIterateStore, useIterateStore } from "../iterateStore";
import { useCodeSession, useCodeSessionAction } from "src/api/develop/r2";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const EXPERIMENT = "11111111-1111-4111-8111-111111111111";
const PARENT = "22222222-2222-4222-8222-222222222222";
const CHILD = "33333333-3333-4333-8333-333333333333";
const DATASET = "44444444-4444-4444-8444-444444444444";
const ROW = "55555555-5555-4555-8555-555555555555";
const RUN_URL = `/model-hub/experiments/v2/${EXPERIMENT}/runs/`;
const SESSION_URL = `${RUN_URL}${PARENT}/session/`;
const originalMessage = "Answer the question.";
const editedMessage = "Answer briefly and retain punctuation.";
const savedDraft = {
  tab: "prompt",
  scope: "all",
  rows: [],
  messages: [editedMessage],
  model: { temperature: 0.2, maxTokens: 256 },
  trials: 1,
  carryOver: true,
  quickTest: false,
};
const session = (draft = {}) => ({
  experiment_id: EXPERIMENT,
  run_id: PARENT,
  draft,
});
const envelope = (result) => ({ data: { status: true, result } });
let client;

function Wrapper({ children }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/dashboard/develop/experiment/${EXPERIMENT}/data`]}
      >
        {children}
      </MemoryRouter>
    </QueryClientProvider>
  );
}
Wrapper.propTypes = { children: PropTypes.node };

function mountDock() {
  useIterateStore.getState().open({ runId: PARENT });
  return render(<IterateDock datasetId={DATASET} runIds={[PARENT]} />, {
    wrapper: Wrapper,
  });
}
const requestsTo = (mock, url) =>
  mock.mock.calls.filter(([path]) => path === url);

beforeEach(() => {
  vi.clearAllMocks();
  resetIterateStore();
  setLaunchOverrideForTest({ launch: false });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  h.configs = {
    isLoading: false,
    data: {
      results: [
        {
          run_id: PARENT,
          experiment_id: EXPERIMENT,
          dataset_id: DATASET,
          label: "#1",
          status: "Completed",
          trials: 1,
          config: {
            kind: "prompt",
            prompt: {
              version: "V1",
              messages: [{ role: "system", content: originalMessage }],
            },
            model: {
              id: "model-a",
              params: { temperature: 0.7, max_tokens: 512 },
            },
            trials: 1,
          },
        },
      ],
    },
  };
  h.matrix = {
    isLoading: false,
    data: {
      rows: [{ row_id: ROW, n: 1, cells: { [PARENT]: { trials: [0] } } }],
    },
  };
  h.get.mockImplementation(async (url) => {
    if (url === SESSION_URL) return envelope(session());
    // The real iteration store polls the catalogue after submission.
    if (url === `/model-hub/datasets/${DATASET}/runs/`)
      return envelope({ results: [] });
    throw new Error(`Unexpected GET ${url}`);
  });
  h.post.mockImplementation(async (url, body) => {
    if (url === SESSION_URL) return envelope(session(body.draft));
    if (url === RUN_URL)
      return envelope({
        experiment_id: EXPERIMENT,
        run_id: CHILD,
        label: "#2",
        rows_to_run: 1,
        rows_carried: 0,
        attempts: 1,
        listed: true,
      });
    throw new Error(`Unexpected POST ${url}`);
  });
});

afterEach(() => {
  cleanup();
  resetIterateStore();
  client.clear();
  setLaunchOverrideForTest(null);
});

describe("iteration transport", () => {
  it("submits edited prompt and sampling settings to the same experiment and tracks the returned run", async () => {
    mountDock();
    fireEvent.click(await screen.findByRole("tab", { name: "Prompt" }));
    fireEvent.change(
      await screen.findByRole("textbox", { name: "system message" }),
      {
        target: { value: editedMessage },
      },
    );
    fireEvent.click(screen.getByRole("tab", { name: "Model & params" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "Temperature" }), {
      target: { value: "0.2" },
    });
    fireEvent.change(screen.getByRole("spinbutton", { name: "Max tokens" }), {
      target: { value: "256" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Run the fix on 1 row" }),
    );
    await waitFor(() => expect(requestsTo(h.post, RUN_URL)).toHaveLength(1));
    expect(requestsTo(h.post, RUN_URL)[0][1]).toEqual({
      parent_run_id: PARENT,
      kind: "iteration",
      // The Failed scope is every row here: nothing is left out, so there
      // is nothing to carry (the server refuses carry_over on a subset).
      scope: { type: "failed", row_ids: [ROW] },
      trials: 1,
      carry_over: false,
      changes: [
        { axis: "prompt", field: "messages.0", value: editedMessage },
        { axis: "params", field: "temperature", value: 0.2 },
        { axis: "params", field: "max_tokens", value: 256 },
      ],
    });
    await waitFor(() =>
      expect(useIterateStore.getState().active?.runId).toBe(CHILD),
    );
    expect(useIterateStore.getState().active.baseId).toBe(PARENT);
    expect(h.configs.data.results[0].config.prompt.messages[0].content).toBe(
      originalMessage,
    );
  });

  it("submits sampling settings through the mounted dock and tracks the returned run", async () => {
    mountDock();
    fireEvent.change(
      await screen.findByRole("spinbutton", { name: "Temperature" }),
      {
        target: { value: "0.2" },
      },
    );
    fireEvent.change(screen.getByRole("spinbutton", { name: "Max tokens" }), {
      target: { value: "256" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Run the fix on 1 row" }),
    );
    await waitFor(() => expect(requestsTo(h.post, RUN_URL)).toHaveLength(1));
    expect(requestsTo(h.post, RUN_URL)[0][1]).toEqual({
      parent_run_id: PARENT,
      kind: "iteration",
      // The Failed scope is every row here: nothing is left out, so there
      // is nothing to carry (the server refuses carry_over on a subset).
      scope: { type: "failed", row_ids: [ROW] },
      trials: 1,
      carry_over: false,
      changes: [
        { axis: "params", field: "temperature", value: 0.2 },
        { axis: "params", field: "max_tokens", value: 256 },
      ],
    });
    await waitFor(() =>
      expect(useIterateStore.getState().active?.runId).toBe(CHILD),
    );
    expect(useIterateStore.getState().active.baseId).toBe(PARENT);
    expect(h.configs.data.results[0].config.model.params).toEqual({
      temperature: 0.7,
      max_tokens: 512,
    });
  });

  it("loads a persisted draft from the nested session when opened", async () => {
    h.get.mockResolvedValue(envelope(session(savedDraft)));
    mountDock();
    await waitFor(() => expect(requestsTo(h.get, SESSION_URL)).toHaveLength(1));
    await waitFor(() =>
      expect(
        screen.getByRole("textbox", { name: "system message" }),
      ).toHaveValue(editedMessage),
    );
    fireEvent.click(screen.getByRole("tab", { name: "Model & params" }));
    expect(screen.getByRole("spinbutton", { name: "Temperature" })).toHaveValue(
      0.2,
    );
    expect(screen.getByRole("spinbutton", { name: "Max tokens" })).toHaveValue(
      256,
    );
  });

  it("persists an edited draft and restores it after a fresh client mount", async () => {
    let persisted = session();
    h.get.mockImplementation(async (url) => {
      if (url === SESSION_URL) return envelope(persisted);
      throw new Error(`Unexpected GET ${url}`);
    });
    h.post.mockImplementation(async (url, body) => {
      if (url !== SESSION_URL) throw new Error(`Unexpected POST ${url}`);
      persisted = session(body.draft);
      return envelope(persisted);
    });
    const view = mountDock();
    fireEvent.change(
      await screen.findByRole("spinbutton", { name: "Temperature" }),
      {
        target: { value: "0.2" },
      },
    );
    await waitFor(() =>
      expect(
        requestsTo(h.post, SESSION_URL).some(
          ([, body]) => body.draft?.model?.temperature === 0.2,
        ),
      ).toBe(true),
    );
    expect(requestsTo(h.post, RUN_URL)).toHaveLength(0);
    view.unmount();
    resetIterateStore();
    client.clear();
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    mountDock();
    await waitFor(() =>
      expect(
        screen.getByRole("spinbutton", { name: "Temperature" }),
      ).toHaveValue(0.2),
    );
  });

  it("reads and writes session bodies through existing hooks without leaking routing fields", async () => {
    const { result } = renderHook(
      () => ({
        read: useCodeSession({ experimentId: EXPERIMENT, runId: PARENT }),
        write: useCodeSessionAction(),
      }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.read.data).toEqual(session()));
    expect(requestsTo(h.get, SESSION_URL)).toHaveLength(1);
    await act(async () => {
      await result.current.write.mutateAsync({
        experimentId: EXPERIMENT,
        runId: PARENT,
        datasetId: DATASET,
        draft: savedDraft,
      });
    });
    expect(requestsTo(h.post, SESSION_URL)).toEqual([
      [SESSION_URL, { draft: savedDraft }],
    ]);
    await waitFor(() =>
      expect(result.current.write.data).toEqual(session(savedDraft)),
    );
    await waitFor(() => expect(requestsTo(h.get, SESSION_URL)).toHaveLength(2));
  });
});
