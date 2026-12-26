import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// The page's own reads run here: the explanation, the property catalog and
// the split go through their real hooks and paths, and only the answers
// over HTTP are made up.
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import axios from "src/utils/axios";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { whyKeys } from "../whyApi";
import WhyPage from "../WhyPage";
import {
  breakdownExplanation,
  explanation,
  planSplitResult,
  serviceSplit,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const PAGE = "/dashboard/insights/:observeId/reports/why/:explanationId";
const urlOf = (id) => `/dashboard/insights/p1/reports/why/${id}`;
const DECOMPOSE = "/tracer/why/decompose/";
const CATALOG = "/tracer/dashboard/metrics/";
const CATALOG_KEY = "property-catalog-current-v2";
const PLAN_ANSWER = "free −42 · overall −31";
const SAVED_ANSWER = "checkout −37 · overall −31";
const REFUSED = "Can't read splits in this project";

const ok = (result) => ({ data: { status: true, result } });

// A page of the property catalog as an activated catalog writes it; a next
// cursor means more pages follow.
const catalogPage = (names, next = null) => ({
  metrics: names.map((name) => ({
    name,
    property_id: `custom_attribute:${name}`,
    attribute_types: ["string"],
  })),
  total: null,
  total_is_exact: false,
  page_size: 50,
  has_more: next !== null,
  next_cursor: next,
  catalog_epoch: 1,
  catalog_revision: 7,
  activation_fingerprint: "a".repeat(64),
  query_complete: true,
  query_exact: true,
  query_status: "complete",
  query_provenance: "activated_property_catalog",
});

// A split row as the decompose read writes it.
const row = (key, r0, r1, extra = {}) => ({
  key,
  kind: "value",
  n0: 400,
  n1: 420,
  r0,
  r1,
  change: r1 - r0,
  range: 4.1,
  worst: false,
  ...extra,
});

const isCatalog = (query) => query.queryKey[1] === CATALOG_KEY;

// What the server answers, by path, set per test. A read with no answer
// fails, so nothing reaches the network.
let answers;
let calls;
const answer = (path, body) => {
  calls.push({ path, body });
  const reply = answers[path];
  return reply
    ? Promise.resolve().then(() => reply(body ?? {}))
    : Promise.reject(new Error(`No answer for ${path}`));
};
const callsTo = (path) => calls.filter((call) => call.path === path);

function OpenNext() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(urlOf("e2"))}>
      Open e2
    </button>
  );
}

function renderPage({ cached = [] } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  cached.forEach((saved) =>
    client.setQueryData(whyKeys.explanation(saved.id), saved),
  );
  const view = render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[urlOf("e1")]}>
          <OpenNext />
          <Routes>
            <Route path={PAGE} element={<WhyPage />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

const where = () => screen.getByTestId("why-where");
const picker = () =>
  within(where()).queryByRole("button", { name: /^Split by: / });
const answerText = () => within(where()).getByTestId("why-where-answer");
const rowTexts = () =>
  within(where())
    .queryAllByTestId("why-where-row")
    .map((item) => item.textContent);
const openMenu = () => {
  fireEvent.click(picker());
  return screen.getByRole("menu");
};
const pick = async (name) => {
  const menu = openMenu();
  fireEvent.click(await within(menu).findByRole("menuitem", { name }));
};

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  calls = [];
  answers = {
    [DECOMPOSE]: () => ok(planSplitResult()),
    [CATALOG]: () => ok(catalogPage(["plan", "region"])),
  };
  vi.spyOn(axios, "post").mockImplementation((path, body) =>
    answer(path, body),
  );
  vi.spyOn(axios, "get").mockImplementation((path, config) =>
    answer(path, config?.params),
  );
});

afterEach(() => {
  axios.get.mockRestore();
  axios.post.mockRestore();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("Split by, read for real", () => {
  // Fails until the explanation read is in the generated contract: the
  // real path is resolved before anything is sent.
  it("reaches the picker through the real explanation read", async () => {
    answers["/tracer/why/explanations/e1/"] = () => ok(breakdownExplanation());
    renderPage();
    await waitFor(() =>
      expect(callsTo("/tracer/why/explanations/e1/")).toHaveLength(1),
    );
    expect(await screen.findByTestId("why-where")).toBeInTheDocument();
    expect(picker()).toHaveAccessibleName("Split by: Auto");
    expect(answerText()).toHaveTextContent(SAVED_ANSWER);
  });

  it("opens the next explanation on Auto, with its own rows, and reads no split for it", async () => {
    const next = breakdownExplanation({
      id: "e2",
      request: {
        ...explanation().request,
        metric: { type: "system_metric", id: "error_rate" },
      },
      result: {
        decompose: serviceSplit({
          delta: 9.2,
          delta_display: 9,
          segments: [
            row("billing", 10, 30, { worst: true }),
            row("search", 12, 14),
          ],
        }),
      },
    });
    renderPage({ cached: [breakdownExplanation(), next] });
    await pick("plan");
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    expect(callsTo(DECOMPOSE)).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Open e2" }));
    await waitFor(() =>
      expect(answerText()).toHaveTextContent("billing +20 · overall +9"),
    );
    // The pick stayed with the first explanation.
    expect(picker()).toHaveAccessibleName("Split by: Auto");
    expect(rowTexts()).toEqual(["billing+20", "search+2"]);
    expect(screen.queryByText(PLAN_ANSWER)).toBeNull();
    expect(callsTo(DECOMPOSE)).toHaveLength(1);
  });

  it("reads the failed second page again on one Retry, and shows it", async () => {
    let second = 0;
    answers[CATALOG] = (body) => {
      if (!body.cursor) return ok(catalogPage(["plan"], "c2"));
      second += 1;
      return second === 1
        ? Promise.reject({ statusCode: 503 })
        : ok(catalogPage(["region"]));
    };
    renderPage({ cached: [breakdownExplanation()] });
    const menu = openMenu();
    expect(
      await within(menu).findByRole("menuitem", { name: "plan" }),
    ).toBeInTheDocument();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Show more" }));
    const retry = await within(menu).findByRole("menuitem", { name: /Retry/ });
    expect(within(menu).getByRole("menuitem", { name: "plan" })).toBeVisible();
    fireEvent.click(retry);
    expect(
      await within(menu).findByRole("menuitem", { name: "region" }),
    ).toBeInTheDocument();
    expect(within(menu).getByRole("menuitem", { name: "plan" })).toBeVisible();
    // The first page once, then the second page from its own cursor, twice.
    expect(callsTo(CATALOG).map((call) => call.body.cursor)).toEqual([
      undefined,
      "c2",
      "c2",
    ]);
  });

  it("drops the attribute names and their cache when a later read is refused", async () => {
    const { client } = renderPage({ cached: [breakdownExplanation()] });
    const menu = openMenu();
    expect(
      await within(menu).findByRole("menuitem", { name: "plan" }),
    ).toBeInTheDocument();
    answers[CATALOG] = () => Promise.reject({ statusCode: 403 });
    await act(() => client.invalidateQueries({ predicate: isCatalog }));
    await waitFor(() => expect(answerText()).toHaveTextContent(REFUSED));
    expect(screen.queryByText("plan")).toBeNull();
    expect(screen.queryByRole("menu")).toBeNull();
    expect(picker()).toBeNull();
    expect(rowTexts()).toEqual([]);
    expect(client.getQueryCache().findAll({ predicate: isCatalog })).toEqual(
      [],
    );
  });

  it("drops every split of a project refused to the person, and offers none again", async () => {
    const { client } = renderPage({ cached: [breakdownExplanation()] });
    // A split read in another project is not this refusal's.
    const elsewhere = { project_id: "p9", segment_key: "attr:plan" };
    client.setQueryData(whyKeys.split(elsewhere), planSplitResult());
    await pick("plan");
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    answers[DECOMPOSE] = () =>
      Promise.reject({ statusCode: 404, code: "project_not_found" });
    await pick("region");
    await waitFor(() => expect(answerText()).toHaveTextContent(REFUSED));
    // No rows, saved or read, and no way back to the plan split read before.
    expect(rowTexts()).toEqual([]);
    expect(picker()).toBeNull();
    const projects = client
      .getQueryCache()
      .findAll({ queryKey: whyKeys.split(null).slice(0, 2) })
      .map((query) => query.queryKey[2]?.project_id)
      .filter(Boolean);
    expect(projects).toEqual(["p9"]);
  });

  it("keeps Auto and the saved split when only the eval is gone", async () => {
    renderPage({ cached: [breakdownExplanation()] });
    await pick("plan");
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    answers[DECOMPOSE] = () =>
      Promise.reject({ statusCode: 404, code: "eval_not_found" });
    await pick("region");
    await waitFor(() =>
      expect(answerText()).toHaveTextContent("Could not load this split"),
    );
    // Not a refusal of the project: no retry, but the picker stays.
    expect(within(where()).queryByRole("button", { name: "Retry" })).toBeNull();
    expect(picker()).toHaveAccessibleName("Split by: region");
    await pick(/^Auto/);
    expect(answerText()).toHaveTextContent(SAVED_ANSWER);
    expect(rowTexts()).toHaveLength(5);
    // The split read before stays read: picked again, it is not read again.
    await pick("plan");
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    expect(callsTo(DECOMPOSE).map((call) => call.body.segment_key)).toEqual([
      "attr:plan",
      "attr:region",
    ]);
  });
});
