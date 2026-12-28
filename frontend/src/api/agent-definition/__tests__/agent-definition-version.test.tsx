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
import { agentKeys } from "src/api/agents/agentKeys";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { getApiErrorText } from "src/utils/apiError";
import {
  getAgentDefinitionCreationErrorMessage,
  useAgentDefinitionVersions,
  useCreateAgentDefinition,
  useCreateAgentDefinitionVersion,
} from "../agent-definition-version";

const AGENT_ID = "11111111-1111-4111-8111-111111111111";
const OTHER_AGENT_ID = "22222222-2222-4222-8222-222222222222";
const VERSION_ID = "33333333-3333-4333-8333-333333333333";
const CREATE_URL = "*/simulate/agent-definitions/create/";
const VERSIONS_URL = "*/simulate/agent-definitions/:agentId/versions/";
const CREATE_VERSION_URL =
  "*/simulate/agent-definitions/:agentId/versions/create/";
const UNCONFIRMED =
  "Agent definition creation could not be confirmed. Check the agent definitions before trying again.";

const server = setupServer();

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
  // The fixtures hold only what these hooks read, not the whole contract.
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => server.resetHandlers());
afterAll(() => {
  server.close();
  vi.restoreAllMocks();
});

const refused = (status: number, code: string, message: string) =>
  HttpResponse.json(
    {
      status: false,
      code,
      detail: message,
      message,
      error: message,
      result: message,
    },
    { status },
  );

function renderWithClient<Result>(useSubject: () => Result) {
  // An app that retries everything, so a hook that must not says so itself.
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: 2, retryDelay: 0 },
    },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { ...renderHook(useSubject, { wrapper }), queryClient };
}

describe("creating an agent", () => {
  const NEW_AGENT = {
    agent_name: "Support",
    agent_type: "text" as const,
    commit_message: "First version",
    inbound: true,
  };

  async function create(answer: () => Response) {
    let requests = 0;
    server.use(
      http.post(CREATE_URL, () => {
        requests += 1;
        return answer();
      }),
    );
    const onSuccess = vi.fn();
    const onError = vi.fn();
    const { result } = renderWithClient(() =>
      useCreateAgentDefinition({ onSuccess, onError }),
    );
    act(() => result.current.mutate(NEW_AGENT));
    await waitFor(() => expect(result.current.isPending).toBe(false));
    await waitFor(() =>
      expect(onSuccess.mock.calls.length + onError.mock.calls.length).toBe(1),
    );
    return {
      requests,
      created: onSuccess.mock.calls.length === 1,
      message:
        onError.mock.calls.length === 1
          ? getAgentDefinitionCreationErrorMessage(onError.mock.calls[0][0])
          : null,
    };
  }

  it("hands back the new agent", async () => {
    expect(
      await create(() =>
        HttpResponse.json({ agent: { id: AGENT_ID } }, { status: 201 }),
      ),
    ).toEqual({ requests: 1, created: true, message: null });
  });

  it.each([
    { list: "every agent", key: agentKeys.allDefinitions },
    {
      list: "a page of the agents table",
      key: agentKeys.definitionPage({ page: 0, pageSize: 25, search: "" }),
    },
  ])("has $list read again", async ({ key }) => {
    server.use(
      http.post(CREATE_URL, () =>
        HttpResponse.json({ agent: { id: AGENT_ID } }, { status: 201 }),
      ),
    );
    const { result, queryClient } = renderWithClient(() =>
      useCreateAgentDefinition(),
    );
    queryClient.setQueryData<object>(key, {});

    await act(async () => {
      await result.current.mutateAsync(NEW_AGENT);
    });

    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
  });

  it("shows the reason a 4xx gives", async () => {
    expect(
      await create(() =>
        refused(403, "viewer_read_only", "Viewers can't create an agent."),
      ),
    ).toEqual({
      requests: 1,
      created: false,
      message: "Viewers can't create an agent.",
    });
  });

  it.each([500, 502, 503])(
    "never repeats a %i's own text, and says to check first",
    async (status) => {
      expect(
        await create(() =>
          refused(
            status,
            "viewer_read_only",
            "relation simulate_agent does not exist",
          ),
        ),
      ).toEqual({ requests: 1, created: false, message: UNCONFIRMED });
    },
  );

  it("says the same when no answer comes, and doesn't send it again", async () => {
    expect(await create(() => HttpResponse.error())).toEqual({
      requests: 1,
      created: false,
      message: UNCONFIRMED,
    });
  });
});

describe("an agent's versions", () => {
  const versionPage = (page: number, last: number) => ({
    count: last,
    next: page < last ? `https://api.example.test/?page=${page + 1}` : null,
    current_page: page,
    total_pages: last,
    results: [{ id: `version-${last - page + 1}` }],
  });

  it("are read one page at a time, until there are no more", async () => {
    const asked: string[] = [];
    server.use(
      http.get(VERSIONS_URL, ({ request, params }) => {
        const { search } = new URL(request.url);
        asked.push(`${params.agentId}${search}`);
        const page = Number(new URLSearchParams(search).get("page"));
        return HttpResponse.json(versionPage(page, 2));
      }),
    );
    const { result } = renderWithClient(() =>
      useAgentDefinitionVersions({
        selectedAgentId: AGENT_ID,
        refetchInterval: false,
      }),
    );
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    expect(asked).toEqual([`${AGENT_ID}?page=1&limit=10`]);

    await act(async () => {
      await result.current.fetchNextPage();
    });

    await waitFor(() => expect(result.current.hasNextPage).toBe(false));
    expect(asked.slice(1)).toEqual([`${AGENT_ID}?page=2&limit=10`]);
    expect(
      result.current.data?.pages.flatMap((page) =>
        page.results.map(({ id }) => id),
      ),
    ).toEqual(["version-2", "version-1"]);
  });

  it("are not asked for before an agent is known", () => {
    const { result } = renderWithClient(() =>
      useAgentDefinitionVersions({
        selectedAgentId: undefined,
        refetchInterval: false,
      }),
    );

    expect(result.current.fetchStatus).toBe("idle");
  });
});

describe("saving a new version", () => {
  const READ_AGAIN = {
    "the agent's versions": agentKeys.versionList(AGENT_ID),
    "every agent, with its latest version": agentKeys.allDefinitions,
    "a page of the agents table": agentKeys.definitionPage({
      page: 0,
      pageSize: 25,
      search: "",
    }),
  };
  const LEFT_ALONE = {
    "another agent's versions": agentKeys.versionList(OTHER_AGENT_ID),
    "a saved version, which never changes": agentKeys.version(
      AGENT_ID,
      VERSION_ID,
    ),
  };

  async function save(answer: () => Response) {
    const sent: unknown[] = [];
    server.use(
      http.post(CREATE_VERSION_URL, async ({ request, params }) => {
        sent.push({ agentId: params.agentId, body: await request.json() });
        return answer();
      }),
    );
    const onSuccess = vi.fn();
    const { result, queryClient } = renderWithClient(() =>
      useCreateAgentDefinitionVersion({
        agentDefinitionId: AGENT_ID,
        onSuccess,
        errorHandled: true,
      }),
    );
    const reads = { ...READ_AGAIN, ...LEFT_ALONE };
    Object.values(reads).forEach((key) =>
      queryClient.setQueryData<object>(key, {}),
    );

    const outcome = await act(() =>
      result.current
        .mutateAsync({ description: "New prompt", commit_message: "v2" })
        .then(
          () => null,
          (error: unknown) => error,
        ),
    );

    const readAgain = Object.entries(reads)
      .filter(([, key]) => queryClient.getQueryState(key)?.isInvalidated)
      .map(([name]) => name);
    return { sent, outcome, readAgain, onSuccess };
  }

  it("sends the change and reads again only what shows it", async () => {
    const { sent, outcome, readAgain, onSuccess } = await save(() =>
      HttpResponse.json({ version: { id: VERSION_ID } }, { status: 201 }),
    );

    expect(sent).toEqual([
      {
        agentId: AGENT_ID,
        body: { description: "New prompt", commit_message: "v2" },
      },
    ]);
    expect(outcome).toBeNull();
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(readAgain).toEqual(Object.keys(READ_AGAIN));
  });

  it("reads nothing again when a Viewer is refused, and keeps the reason", async () => {
    const { outcome, readAgain, onSuccess } = await save(() =>
      refused(
        403,
        "viewer_read_only",
        "Viewers can't create an agent version.",
      ),
    );

    expect(getApiErrorText(outcome, ["detail"])).toBe(
      "Viewers can't create an agent version.",
    );
    expect(readAgain).toEqual([]);
    expect(onSuccess).not.toHaveBeenCalled();
  });
});
