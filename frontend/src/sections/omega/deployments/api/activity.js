import { useRef } from "react";
import { useQuery } from "@tanstack/react-query";

import { apiPath } from "src/api/contracts/api-surface";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { currentScope } from "src/sections/omega/code/target";
import axios from "src/utils/axios";

import { unnamedMembers } from "../lib/changeStory";
import { useDeploymentsApi } from "./DeploymentsApiContext";
import { deploymentKeys, useScope } from "./queries";

const PAGE = 100;
const MAX_PAGES = 5;
const NOBODY = new Map();

/** The names of an organization's members by user ID, at most 500 of them. */
async function readPeople(organizationId) {
  const url = apiPath("/model-hub/organizations/{organization_id}/users/", {
    organization_id: organizationId,
  });
  const names = new Map();
  for (let page = 1; page <= MAX_PAGES; page += 1) {
    // One page after the other: most organizations have one.
    // eslint-disable-next-line no-await-in-loop
    const { data } = await axios.get(url, { params: { page, limit: PAGE } });
    (data?.results ?? []).forEach(({ id, name, email }) => {
      if (name || email) names.set(String(id), name || email);
    });
    if (page >= (data?.total_pages ?? 1)) break;
  }
  return names;
}

/**
 * Who made the changes of a deployment and which settings they touched, read
 * again after each change. `events` is undefined until it is read once and
 * where it cannot be read, `people` until the members are read or cannot be.
 * The page then says less, never something else, and shows no error: nothing
 * that the person did has failed.
 */
export function useChangeStory(deployment) {
  const api = useDeploymentsApi();
  const scope = useScope();
  const userId = useSafeAuthContext().user?.id ?? null;
  const { organizationId } = currentScope();
  const { operation } = deployment;
  const { data } = useQuery({
    queryKey: [
      ...deploymentKeys.one(scope, deployment.id),
      "activity",
      operation?.seq ?? 0,
      operation?.endedAt ?? "",
    ],
    queryFn: () =>
      api.getActivityEvents(deployment.id).then((answer) => answer.events),
    enabled: typeof api?.getActivityEvents === "function",
    retry: false,
    meta: { errorHandled: true },
  });
  // What was read before the last change ended is still true, also when the
  // next reading fails.
  const last = useRef({});
  if (data) last.current = { of: deployment.id, events: data };
  const events =
    last.current.of === deployment.id ? last.current.events : undefined;
  const { data: names, isError } = useQuery({
    queryKey: ["omega-people", organizationId],
    queryFn: () => readPeople(organizationId),
    enabled:
      Boolean(organizationId) && unnamedMembers(events, userId).length > 0,
    staleTime: 5 * 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
  const people = names ?? (isError || !organizationId ? NOBODY : undefined);
  return { events, userId, people, revisions: deployment.revisions };
}
