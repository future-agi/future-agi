import { bypass, http, HttpResponse } from "msw";
import { HOST_API } from "src/config-global";
import {
  decorateEnvironment,
  decorateValues,
  readStore,
  record,
  withoutVisibleNames,
  writeStore,
} from "./envVisibility";

// The real backend does not know `visible_names` yet (harness jobs reject
// unknown fields), so it is taken off before the request goes on.
async function forward(request, body) {
  const init = { method: request.method, headers: request.headers };
  if (body !== undefined) init.body = JSON.stringify(withoutVisibleNames(body));
  const res = await fetch(bypass(new Request(request.url, init)));
  if (!res.ok) return { res };
  return { res, data: await res.json() };
}

const respond = ({ res, data }) =>
  data === undefined ? res : HttpResponse.json(data, { status: res.status });

const sendAndRecord = (path, group, idOf, valuesOf) =>
  http.post(`${HOST_API}${path}`, async ({ request, params }) => {
    const body = await request.clone().json();
    const answer = await forward(request, body);
    if (answer.data !== undefined) {
      writeStore(
        record(
          readStore(),
          group,
          idOf(params, answer.data),
          valuesOf(body),
          body.visible_names,
          body.remove_names,
        ),
      );
    }
    return respond(answer);
  });

const decorated = (path, decorate) =>
  http.get(`${HOST_API}${path}`, async ({ request, params }) => {
    const answer = await forward(request);
    if (answer.data === undefined) return answer.res;
    return HttpResponse.json(decorate(readStore(), params, answer.data), {
      status: answer.res.status,
    });
  });

const resultOf = (data) => data?.result ?? data;

export const envVisibilityHandlers = [
  sendAndRecord(
    "/simulate/agents/connect/",
    "agents",
    (_params, data) => resultOf(data)?.agent_id,
    (body) => body.env_values,
  ),
  sendAndRecord(
    "/simulate/agent-definitions/:agentId/versions/change/",
    "agents",
    (params) => params.agentId,
    (body) => body.secret_values,
  ),
  sendAndRecord(
    "/simulate/api/harness-jobs/",
    "envs",
    (_params, data) => resultOf(data)?.id,
    (body) => body.credential_values,
  ),
  decorated(
    "/simulate/agent-definitions/:agentId/versions/:versionId/values/",
    (store, params, data) => decorateValues(store, params.agentId, data),
  ),
  decorated("/simulate/api/harness-environments/:id/", (store, _params, data) =>
    decorateEnvironment(store, data),
  ),
];
