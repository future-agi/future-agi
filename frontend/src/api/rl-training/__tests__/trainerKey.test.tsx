import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import type { SecretKeyCreateResponseApi } from "src/generated/api-contracts/api.schemas";
import { endpoints } from "src/utils/axios";
import { rlTrainingKeys } from "../keys";
import { useCreateTrainerKey } from "../trainerKey";

const ENV_ID = "11111111-1111-4111-8111-111111111111";
const OTHER_ENV_ID = "22222222-2222-4222-8222-222222222222";
const REFUSAL = "Viewers can't create API keys.";
const CREATE_URL = `*${endpoints.keys.generateSecretKey}`;

const server = setupServer();

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
});
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

const created = (name: string) =>
  HttpResponse.json<SecretKeyCreateResponseApi>({
    status: true,
    result: {
      key_id: "33333333-3333-4333-8333-333333333333",
      key_name: name,
      api_key: `${name}-api`,
      masked_api_key: "****",
      secret_key: `${name}-secret`,
      masked_secret_key: "****",
      expires_at: null,
    },
  });

function serveKeys(answer: (name: string) => Response = created) {
  const sent: Record<string, unknown>[] = [];
  server.use(
    http.post(CREATE_URL, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      sent.push(body);
      return answer(String(body.key_name));
    }),
  );
  return sent;
}

function renderCreate() {
  const onSuccess = vi.fn();
  const queryClient = new QueryClient();
  queryClient.setQueryData(rlTrainingKeys.access(ENV_ID), {});
  queryClient.setQueryData(rlTrainingKeys.access(OTHER_ENV_ID), {});
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(
    () => useCreateTrainerKey(ENV_ID, { onSuccess }),
    { wrapper },
  );
  const accessReadAgain = (envId: string) =>
    queryClient.getQueryState(rlTrainingKeys.access(envId))?.isInvalidated;
  return { result, onSuccess, accessReadAgain, queryClient };
}

describe("creating a trainer key", () => {
  it.each([
    [
      "for one environment names it",
      "environment" as const,
      { type: "rl_trainer", simulation_environment_id: ENV_ID },
    ],
    [
      "for the workspace names no environment",
      "workspace" as const,
      { type: "rl_trainer" },
    ],
  ])("%s", async (_, scope, body) => {
    const sent = serveKeys();
    const { result } = renderCreate();

    act(() => result.current.mutate({ scope }));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [{ key_name: name, ...rest }] = sent;
    expect(rest).toEqual(body);
    expect(result.current.data).toEqual({
      apiKey: `${name}-api`,
      secretKey: `${name}-secret`,
    });
  });

  it("reads the environment's access again, then tells the caller", async () => {
    serveKeys();
    const { result, onSuccess, accessReadAgain } = renderCreate();

    act(() => result.current.mutate({ scope: "environment" }));

    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
    expect(onSuccess.mock.calls[0][0]).toEqual(result.current.data);
    expect(accessReadAgain(ENV_ID)).toBe(true);
    expect(accessReadAgain(OTHER_ENV_ID)).toBe(false);
  });

  it("never uses one name twice, so a second key can't be refused as a copy", async () => {
    const sent = serveKeys();
    const { result } = renderCreate();

    act(() => {
      result.current.mutate({ scope: "environment" });
      result.current.mutate({ scope: "environment" });
    });

    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[0].key_name).not.toBe(sent[1].key_name);
  });

  it("keeps the server's reason when it is refused, and leaves toasts to the page", async () => {
    serveKeys(() =>
      HttpResponse.json(
        {
          status: false,
          code: "viewer_read_only",
          detail: REFUSAL,
          message: REFUSAL,
          error: REFUSAL,
          result: REFUSAL,
        },
        { status: 403 },
      ),
    );
    const { result, onSuccess, accessReadAgain, queryClient } = renderCreate();

    act(() => result.current.mutate({ scope: "environment" }));

    await waitFor(() =>
      expect(result.current.error).toMatchObject({
        statusCode: 403,
        detail: REFUSAL,
      }),
    );
    expect(onSuccess).not.toHaveBeenCalled();
    expect(accessReadAgain(ENV_ID)).toBe(false);
    const [mutation] = queryClient.getMutationCache().getAll();
    expect(mutation.meta).toEqual({ errorHandled: true });
  });
});
