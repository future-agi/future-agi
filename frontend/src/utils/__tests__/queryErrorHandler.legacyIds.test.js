import { AxiosError } from "axios";
import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";

const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));

const DATASET = "241c0000-0000-4000-8000-000000000010";
const RUN = "241c0000-0000-4000-8000-000000000011";
const LEGACY = `legacy:${RUN}`;
const RESULTS = `/model-hub/datasets/${DATASET}/results/`;
const ANALYSIS = `${RESULTS}analysis/`;
const COPY =
  "Couldn't open this comparison. Go back to Experiments and pick the runs again.";
const TOAST = { variant: "error" };
const WALK = [
  {
    label: "UUID validator",
    text: "runs: Expected a UUID.; baseline: Expected a UUID.",
    fields: { runs: ["Expected a UUID."], baseline: ["Expected a UUID."] },
  },
  {
    label: "run-list and length validators",
    text: "runs: runs must contain UUIDs.; baseline: Ensure this field has no more than 36 characters.",
    fields: {
      runs: ["runs must contain UUIDs."],
      baseline: ["Ensure this field has no more than 36 characters."],
    },
  },
];

let client;
afterEach(() => {
  client?.clear();
  enqueueSnackbar.mockClear();
});

async function refuse({
  url = RESULTS,
  method = "get",
  params = { runs: RUN },
  status = 400,
  data,
  responseHeaders = {},
  requestHeaders = {},
  meta,
  mutation = false,
}) {
  const adapter = vi.fn(async (config) => {
    throw new AxiosError(
      "Request failed",
      AxiosError.ERR_BAD_REQUEST,
      config,
      {},
      {
        config,
        status,
        headers: responseHeaders,
        data,
      },
    );
  });
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
        retry: 1,
        retryDelay: 0, // Keep the app's retry count but don't wait through backoff.
      },
    },
  });
  const read = () =>
    axios.request({ url, method, params, headers: requestHeaders, adapter });
  const request = mutation
    ? client
        .getMutationCache()
        .build(client, { mutationFn: read, meta })
        .execute()
    : client.fetchQuery({ queryKey: ["h15", url], queryFn: read, meta });

  // A contract rejection or unnormalized AxiosError must not satisfy a
  // no-toast assertion. Do not freeze body-supplied provenance fields:
  // the normalizer may overwrite or discard them with trusted metadata.
  const payload = Object.hasOwn(data, "result")
    ? { result: data.result }
    : { detail: data.detail };
  await expect(request).rejects.toMatchObject({
    ...payload,
    statusCode: status,
  });
  expect(adapter).toHaveBeenCalledTimes(mutation ? 1 : 2);
  for (const [config] of adapter.mock.calls) {
    expect(config).toMatchObject({
      url,
      method,
      ...(params ? { params } : {}),
    });
  }
}

function expectRedacted() {
  const observed = enqueueSnackbar.mock.calls;
  expect(
    observed,
    `Observed toast history: ${JSON.stringify(observed)}`,
  ).toEqual([[COPY, TOAST]]);
  for (const [message] of enqueueSnackbar.mock.calls) {
    expect(message).not.toMatch(
      /\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b|legacy:|expected a uuid|must (?:contain uuids|be a (?:valid )?uuid)|no more than 36 characters/i,
    );
  }
}

const walkedCases = [
  ["Results", RESULTS],
  ["Analysis", ANALYSIS],
].flatMap(([endpoint, url]) =>
  WALK.flatMap(({ label, text, fields }) => [
    { title: `${endpoint} ${label} string`, url, result: text },
    {
      title: `${endpoint} ${label} field map`,
      url,
      result: { details: fields },
    },
  ]),
);

it.each(walkedCases)(
  "h15 $title redacts the walked validation toast",
  async ({ url, result }) => {
    await refuse({
      url,
      params: { runs: `${LEGACY},${RUN}` },
      data: { result },
    });
    expectRedacted();
  },
);

it("h15 UUID-only selected-run validation is redacted without a validator phrase", async () => {
  await refuse({
    url: ANALYSIS,
    params: { runs: RUN },
    data: { result: `The selected run ${RUN} could not be used.` },
  });
  expectRedacted();
});

it("h15 a run length validator with a legacy token is redacted", async () => {
  await refuse({
    params: { runs: LEGACY },
    data: {
      result: { runs: [`${LEGACY} has no more than 36 characters allowed.`] },
    },
  });
  expectRedacted();
});

it("h15 a length-only validation for the selected run field is redacted", async () => {
  await refuse({
    params: { runs: LEGACY },
    data: {
      result: {
        baseline: ["Ensure this field has no more than 36 characters."],
      },
    },
  });
  expectRedacted();
});

it("h15 redacts multiline run validators before display sanitization", async () => {
  await refuse({
    data: { result: "runs: Expected a UUID.\nbaseline: Expected a UUID." },
  });
  expectRedacted();
});

it.each([
  "Expected no more than 36 characters for baseline_run_id.",
  "The validator for 'candidate_run_id' allows no more than 36 characters.",
])(
  "h15 redacts a length validator that names a run field: %s",
  async (result) => {
    await refuse({ data: { result } });
    expectRedacted();
  },
);

const FOREIGN_MESSAGE = `The value ${RUN} must be a UUID with no more than 36 characters.`;
const SCOPE_MESSAGE =
  'surface: "datasetList" is not a valid choice.; scope: Must be a valid UUID.';

it.each([
  {
    title:
      "foreign endpoint with a UUID and length validator and spoofed Results path",
    url: `${endpoints.savedViews.list}?return_to=${RESULTS}`,
    params: {},
    data: {
      result: FOREIGN_MESSAGE,
      method: "get",
      url: RESULTS,
      requestMethod: "get",
      requestPath: RESULTS,
      config: { url: RESULTS, method: "get" },
    },
    message: FOREIGN_MESSAGE,
  },
  {
    title: "same endpoint with a length validator for a non-run field",
    params: { runs: RUN },
    data: {
      result: "filter: Ensure this field has no more than 36 characters.",
    },
    message: "filter: Ensure this field has no more than 36 characters.",
  },
  {
    title: "an unrelated multiline result",
    data: { result: "filter: Unsupported value.\nsort: Unsupported value." },
    message: "Something went wrong",
  },
  ...[
    "Expected no more than 36 characters for filter.",
    "Expected no more than 36 characters for custom_baseline_run_id.",
    "filter: Expected no more than 36 characters.; runs: Selection unavailable.",
  ].map((message) => ({
    title: `an unrelated length validator: ${message}`,
    data: { result: message },
    message,
  })),
  {
    title:
      "mutation even when its request method and path look like a Results read",
    mutation: true,
    data: { result: WALK[0].text },
    message: WALK[0].text,
  },
  {
    title: "query using POST rather than GET on the Results path",
    method: "post",
    data: { result: WALK[1].text },
    message: WALK[1].text,
  },
  {
    title: "match only in metadata, headers or request id",
    data: {
      result: "The selected filter is not supported.",
      metadata: { message: LEGACY },
    },
    responseHeaders: { "x-request-id": RUN, "x-validator": WALK[0].text },
    requestHeaders: { "X-Request-ID": LEGACY },
    message: "The selected filter is not supported.",
  },
  {
    title: "non-400 validation",
    status: 422,
    data: { result: WALK[0].text },
    message: WALK[0].text,
  },
])("h15 preserves the BASE toast for $title", async ({ message, ...input }) => {
  await refuse(input);
  expect(enqueueSnackbar.mock.calls).toEqual([[message, TOAST]]);
});

it.each([
  {
    title: "Axios-only non-matching 400 without result",
    data: { detail: "The selected filter is not supported." },
  },
  {
    title: "Axios-only matching 400 without result",
    data: { detail: WALK[0].text },
  },
  {
    title: "meta.errorHandled on an otherwise matching Results 400",
    data: { result: WALK[0].text },
    meta: { errorHandled: true },
  },
  {
    title: "dataset-list scope validation owned by the saved-views menu",
    url: endpoints.develop.r3.savedViews,
    params: { surface: "grid", scope: DATASET },
    data: { result: SCOPE_MESSAGE },
    meta: { errorHandled: true },
  },
])("h15 keeps $title silent", async (input) => {
  await refuse(input);
  expect(enqueueSnackbar).not.toHaveBeenCalled();
});
