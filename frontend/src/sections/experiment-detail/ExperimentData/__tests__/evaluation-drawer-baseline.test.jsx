import React, { useState } from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as notistack from "notistack";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { datasetRunsKey, datasetRunsParams } from "src/api/develop/runs";
import { evalMovementKey } from "src/api/develop/eval-movement";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import axios, { endpoints } from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { ExperimentDetailContext } from "../../experiment-context";
import ExperimentDataView from "../ExperimentDataView";

const EXP = "241c0000-0000-4000-8000-000000000010";
const DATASET = "241c0000-0000-4000-8000-000000000020";
const RUNS = [1, 2, 3].map((n) => ({
  run_id: `241c0000-0000-4000-8000-00000000000${n}`,
  label: `#${n}`,
  name: `Prompt ${n}`,
  comparison_group: "shared-plan",
  kind: "execution",
  status: "Completed",
  trials: 1,
}));
const [A, B, C] = RUNS.map(({ run_id }) => run_id);
// The catalog still shows the view's baseline as pinned; movement can learn
// that it has since been unpinned without starting from a known-null catalog.
const STALE_PIN = B;
const RAW = "No baseline run is pinned for this dataset.";
const UNRELATED = "Evaluation summaries are temporarily unavailable.";
const NOTE =
  "This comparison uses the baseline selected for this view. Evaluation movement is unavailable because the dataset has no pinned baseline.";
const catalogKey = [...datasetRunsKey(DATASET), datasetRunsParams()];
const movementUrl = endpoints.develop.experiment.ciSummary(EXP);
const catalogUrl = endpoints.develop.datasetRuns.list(DATASET);
const detailUrls = [
  endpoints.develop.experiment.getExperimentDetails(EXP),
  endpoints.develop.experiment.experimentDetail(EXP),
];
const evalListUrl = endpoints.develop.eval.getEvalsList(DATASET);
const reply = (result) => ({ data: { status: true, result } });
const catalog = (pinned_run_id) =>
  reply({
    results: RUNS,
    pinned_run_id,
    count: RUNS.length,
    offset: 0,
    has_more: false,
  });
const summary = reply({
  rows: [],
  total: 0,
  pagination: { page: 0, has_more: false },
  scope: { complete: true },
  summary: { runs: RUNS, metrics: [] },
});
const theme = createTheme({
  palette: palette("light"),
  customShadows: { drawer: "none" },
});
const auth = { user: { id: "reviewer" }, role: "Member" };

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function Host() {
  const [evaluateOpen, setEvaluateOpen] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <ExperimentDetailContext.Provider value={{ evaluateOpen, setEvaluateOpen }}>
      <output aria-label="Current address">{location.search}</output>
      <button type="button" onClick={() => navigate(`?baseline=${A}`)}>
        Compare with first run
      </button>
      <ExperimentDataView />
    </ExperimentDetailContext.Provider>
  );
}

let client;
afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function setup({ pinned, read, readCatalog, saved = [], width = 390 } = {}) {
  vi.stubGlobal("innerWidth", width);
  vi.spyOn(window, "matchMedia").mockImplementation((media) => ({
    media,
    matches: [...media.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, kind, px]) => (kind === "min" ? width >= +px : width <= +px),
    ),
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
  }));
  const enqueue = vi
    .spyOn(notistack, "enqueueSnackbar")
    .mockImplementation(() => "test-key");
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        retry: 1,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
      },
    },
  });
  if (pinned !== undefined) client.setQueryData(catalogKey, catalog(pinned));
  const get = vi
    .spyOn(axios, "get")
    .mockImplementation(async (path, { params } = {}) => {
      if (path === movementUrl) return read(params.run_id);
      if (detailUrls.includes(path))
        return reply({
          dataset_id: DATASET,
          runs: RUNS,
          runs_total: RUNS.length,
          runs_has_more: false,
          column_config: [],
        });
      if (path === evalListUrl) return reply({ evals: saved });
      if (path === catalogUrl)
        return readCatalog && !params?.include
          ? readCatalog()
          : catalog(pinned);
      if (path === `/model-hub/datasets/${DATASET}/results/`) return summary;
      return reply({ results: [] });
    });
  render(
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={auth}>
        <ThemeProvider theme={theme}>
          <MemoryRouter
            initialEntries={[`/experiments/${EXP}/data?baseline=${B}`]}
          >
            <Routes>
              <Route
                path="/experiments/:experimentId/data"
                element={<Host />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
  return { enqueue, get, user: userEvent.setup() };
}

async function openEvaluations(user) {
  const toolbar = within(await screen.findByTestId("results-toolbar"));
  const more = toolbar.queryByRole("button", { name: "More actions" });
  if (more) {
    await user.click(more);
    await user.click(
      await screen.findByRole("menuitem", { name: "Add evaluations" }),
    );
    return more;
  }
  const add = toolbar.getByRole("button", { name: "Add evaluations" });
  await user.click(add);
  return add;
}

const settled = (id) =>
  waitFor(() =>
    expect(client.getQueryState(evalMovementKey(EXP, id))?.status).toBe(
      "error",
    ),
  );
const asked = (get) => get.mock.calls.filter(([path]) => path === movementUrl);

it("announces one settled refusal inside All evaluations and returns keyboard focus to Results", async () => {
  const first = deferred();
  const second = deferred();
  const { enqueue, get, user } = setup({
    pinned: STALE_PIN,
    read: (id) => (id === A ? first.promise : second.promise),
  });
  await waitFor(() => expect(asked(get)).toHaveLength(2));
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  await act(async () => first.reject({ statusCode: 409, result: ` ${RAW} ` }));
  await settled(A);
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  expect(enqueue).not.toHaveBeenCalled();

  const opener = await openEvaluations(user);
  const drawer = await screen.findByRole("dialog", { name: "All evaluations" });
  const close = within(drawer).getByRole("button", {
    name: "Close evaluations",
  });
  const status = within(drawer).getByRole("status");
  expect(drawer).toHaveAccessibleDescription(NOTE);
  expect(status).toHaveTextContent(NOTE);
  expect(status).toHaveAttribute("aria-atomic", "true");
  expect(status).not.toHaveAttribute("tabindex");
  expect(rulesOf(drawer).base).toMatchObject({
    width: "640px",
    "max-width": "100vw",
  });
  expect(rulesOf(close).base).toMatchObject({
    "min-width": "44px",
    "min-height": "44px",
  });
  expect(rulesOf(status).base).toMatchObject({
    "min-width": "0",
    "overflow-wrap": "anywhere",
  });
  expect(
    within(drawer).getByRole("button", { name: "Add Evaluations" }),
  ).toBeEnabled();
  await waitFor(() => expect(close).toHaveFocus());
  await user.keyboard("{Enter}");
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: "All evaluations" }),
    ).not.toBeInTheDocument(),
  );
  expect(opener).toHaveFocus();
  await act(async () =>
    second.reject({ statusCode: 409, detail: RAW, result: RAW }),
  );
  await settled(C);
  expect(enqueue).not.toHaveBeenCalled();
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();

  await openEvaluations(user);
  const reopened = await screen.findByRole("dialog", {
    name: "All evaluations",
  });
  expect(within(reopened).getAllByText(NOTE)).toHaveLength(1);
  const closeAgain = within(reopened).getByRole("button", {
    name: "Close evaluations",
  });
  await waitFor(() => expect(closeAgain).toHaveFocus());
  await user.keyboard("{Escape}");
  await waitFor(() => expect(opener).toHaveFocus());
  expect(screen.getByLabelText("Current address")).toHaveTextContent(
    `baseline=${B}`,
  );
  expect(asked(get)).toEqual([
    [movementUrl, { params: { run_id: A } }],
    [movementUrl, { params: { run_id: C } }],
  ]);
});

it("updates the mounted status and fences an older read after a new pin observation", async () => {
  const first = deferred();
  const second = deferred();
  let readsOfA = 0;
  const { enqueue, get, user } = setup({
    pinned: STALE_PIN,
    read: (id) => {
      if (id === C) return second.promise;
      readsOfA += 1;
      if (readsOfA === 1) return first.promise;
      return { data: { baseline_run_id: C, evaluators: {} } };
    },
  });
  await waitFor(() => expect(asked(get)).toHaveLength(2));
  await openEvaluations(user);
  const drawer = await screen.findByRole("dialog", { name: "All evaluations" });
  const close = within(drawer).getByRole("button", {
    name: "Close evaluations",
  });
  const status = within(drawer).getByRole("status");
  expect(status).toBeEmptyDOMElement();
  await waitFor(() => expect(close).toHaveFocus());
  await act(async () => first.reject({ statusCode: 409, message: RAW }));
  await waitFor(() => expect(status).toHaveTextContent(NOTE));
  expect(status).toBe(within(drawer).getByRole("status"));
  expect(close).toHaveFocus();

  // C stays eligible in the view, but becoming the dataset pin means its
  // old request can settle without a replacement request for C.
  act(() => client.setQueryData(catalogKey, catalog(C)));
  await waitFor(() => expect(status).toBeEmptyDOMElement());
  await waitFor(() => expect(readsOfA).toBe(2));
  await act(async () => second.reject({ statusCode: 409, result: RAW }));
  await settled(C);
  expect(status).toBeEmptyDOMElement();
  act(() => client.setQueryData(catalogKey, catalog(null)));
  expect(status).toBeEmptyDOMElement();
  expect(enqueue).not.toHaveBeenCalled();
  expect(asked(get)).toHaveLength(3);
});

it("does not infer a refusal from a null catalog or silence unrelated read errors", async () => {
  // jsdom has no viewport geometry. Give the real title row and saved Add
  // button their phone rects so the host-local offset can be inspected.
  const actualRect = Element.prototype.getBoundingClientRect;
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function measured() {
      if (this.hasAttribute("data-experiment-evaluations-header"))
        return new DOMRect(16, 16, 358, 44);
      if (
        this.matches("button") &&
        this.textContent.trim() === "Add" &&
        this.closest(".MuiDrawer-paper")
      )
        return new DOMRect(322, 68, 52, 44);
      return actualRect.call(this);
    },
  );
  const first = deferred();
  const second = deferred();
  const { enqueue, get, user } = setup({
    pinned: null,
    saved: [
      {
        id: "eval-1",
        name: "Clarity",
        eval_type: "llm",
        template_name: "Clarity",
        mapping: { output: "model_output" },
        eval_required_keys: ["output"],
      },
    ],
    read: (id) => (id === A ? first.promise : second.promise),
  });
  await openEvaluations(user);
  const drawer = await screen.findByRole("dialog", { name: "All evaluations" });
  expect(within(drawer).getByRole("status")).toBeEmptyDOMElement();
  expect(asked(get)).toHaveLength(0);

  act(() => client.setQueryData(catalogKey, catalog(B)));
  await waitFor(() => expect(asked(get)).toHaveLength(2));
  await act(async () => {
    first.reject({ statusCode: 422, result: RAW });
    second.reject({ statusCode: 409, result: UNRELATED });
  });
  await settled(A);
  await settled(C);
  expect(within(drawer).getByRole("status")).toBeEmptyDOMElement();
  const chips = within(screen.getByTestId("eval-baseline-chips"));
  expect(await chips.findByText(RAW)).toBeInTheDocument();
  expect(await chips.findByText(UNRELATED)).toBeInTheDocument();
  expect(chips.getAllByText("Retry")).toHaveLength(2);
  expect(enqueue).not.toHaveBeenCalled();
  expect(
    within(drawer).getByRole("button", { name: "Close evaluations" }),
  ).toBeEnabled();
  expect(within(drawer).getByRole("button", { name: "Add" })).toBeEnabled();
  expect(
    within(drawer).getByRole("button", { name: "Run all (1)" }),
  ).toBeEnabled();
  expect(
    [...document.querySelectorAll("style")]
      .map((style) => style.textContent)
      .join("\n"),
  ).toMatch(/body \.fa-toasts-phone\{top:[^}]*120px/);
  expect(asked(get)).toHaveLength(2);
});

it("clears a prior note when the compared run is no longer eligible", async () => {
  const { user } = setup({
    pinned: STALE_PIN,
    read: async (id) => {
      if (id === A) throw { statusCode: 409, result: RAW };
      return { data: { baseline_run_id: B, evaluators: {} } };
    },
  });
  await settled(A);
  await openEvaluations(user);
  expect(await screen.findByText(NOTE)).toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("button", { name: "Compare with first run" }),
  );
  await waitFor(() => expect(screen.queryByText(NOTE)).not.toBeInTheDocument());
});

it("agrees cold and warm: a refusal settled before the catalog confirms no pin still shows, survives a refresh and clears on recovery", async () => {
  const pin = deferred();
  const again = deferred();
  let catalogResponse = pin.promise;
  let readsOfA = 0;
  const { enqueue, get, user } = setup({
    readCatalog: () => catalogResponse,
    read: async (id) => {
      if (id !== A) return { data: { baseline_run_id: B, evaluators: {} } };
      readsOfA += 1;
      if (readsOfA === 1) throw { statusCode: 409, result: RAW };
      return again.promise;
    },
  });
  await screen.findByTestId("results-toolbar");
  await waitFor(() =>
    expect(client.getQueryState(catalogKey)?.fetchStatus).toBe("fetching"),
  );
  expect(asked(get)).toHaveLength(0);
  await act(async () => pin.resolve(catalog(STALE_PIN)));
  await waitFor(() =>
    expect(client.getQueryState(catalogKey)?.status).toBe("success"),
  );
  await settled(A);
  await openEvaluations(user);
  const drawer = await screen.findByRole("dialog", { name: "All evaluations" });
  const status = within(drawer).getByRole("status");
  expect(status).toHaveTextContent(NOTE);
  expect(drawer).toHaveAccessibleDescription(NOTE);

  // A catalog refresh that confirms the refusal keeps the note.
  catalogResponse = catalog(null);
  await act(() => client.refetchQueries({ queryKey: catalogKey, exact: true }));
  expect(status).toHaveTextContent(NOTE);

  // A movement refresh keeps the settled note while in flight, in the same
  // status node, then a successful read clears it.
  act(() => {
    client.refetchQueries({ queryKey: evalMovementKey(EXP, A), exact: true });
  });
  await waitFor(() => expect(readsOfA).toBe(2));
  expect(status).toHaveTextContent(NOTE);
  expect(within(drawer).getAllByRole("status")).toEqual([status]);
  await act(async () =>
    again.resolve({ data: { baseline_run_id: A, evaluators: {} } }),
  );
  await waitFor(() => expect(status).toBeEmptyDOMElement());
  expect(enqueue).not.toHaveBeenCalled();
  expect(asked(get).filter(([, c]) => c.params.run_id === A)).toHaveLength(2);
});
