import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

import {
  authorizeTarget,
  openSignIn,
  serverStartTarget,
  signInHosts,
} from "../connect-flow";

// The reader's own accounts on the organization's per-person MCP servers
// (GET /agentcc/mcp/connect/, M25x): one row per server, with whether the
// reader is connected and whether a sign-in can start here. The API answers
// only the reader's own account, never a teammate's.
export const MY_CONNECTIONS_QUERY_KEY = ["gateway-mcp-my-connections"];

// The list route, or null on a console whose API contract does not list it
// yet; without it the panel is not drawn.
export function myConnectionsRoute() {
  const route = endpoints.gateway?.mcpConnections;
  return typeof route === "string" ? route : null;
}

// `enabled` false holds the read (the page sets it while MCP is off).
export function useMyConnections({
  enabled = true,
  k2Apps = false,
  orgId,
  viewerId,
} = {}) {
  const route = myConnectionsRoute();
  return useQuery({
    queryKey: [
      ...MY_CONNECTIONS_QUERY_KEY,
      k2Apps,
      ...(orgId || viewerId ? [orgId, viewerId] : []),
    ],
    queryFn: async () => {
      const { data } = await axios.get(route);
      const rows = data?.result?.connections;
      return Array.isArray(rows) ? rows : [];
    },
    staleTime: 30_000,
    enabled: Boolean(route) && enabled,
  });
}

// Reads the reader's accounts as last read, from whichever read of the list
// is the newest; [] when none was read. A change reads the list again before
// it settles (useConnectorCatalog.js), so its result is answered from this.
export function useLatestMyConnections() {
  const queryClient = useQueryClient();
  return useCallback(() => {
    const [latest] = queryClient
      .getQueryCache()
      .findAll({ queryKey: MY_CONNECTIONS_QUERY_KEY })
      .filter((query) => Array.isArray(query.state.data))
      .sort((a, b) => b.state.dataUpdatedAt - a.state.dataUpdatedAt);
    return latest ? latest.state.data : [];
  }, [queryClient]);
}

// The servers whose accounts an open app drawer speaks for: after an app is
// disconnected there with its cleanup still pending, the drawer's one
// banner says what is left (with Retry disconnect), so "Your accounts" does
// not list those accounts again behind it. The drawer lets go when it closes
// or the cleanup is confirmed; a row still pending then shows again, as the
// only place left to retry it. Kept in the query client, so every page that
// shares it sees the same.
const HELD_BY_DRAWER_KEY = ["gateway-mcp-accounts-held-by-drawer"];
const NONE_HELD = [];

export function useAccountsHeldByDrawer() {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: HELD_BY_DRAWER_KEY,
    queryFn: () => NONE_HELD,
    initialData: NONE_HELD,
    enabled: false,
    staleTime: Infinity,
    gcTime: Infinity,
  });
  const hold = useCallback(
    (serverIds) =>
      queryClient.setQueryData(
        HELD_BY_DRAWER_KEY,
        serverIds?.length ? [...serverIds] : NONE_HELD,
      ),
    [queryClient],
  );
  return { held: Array.isArray(data) ? data : NONE_HELD, hold };
}

// Holds the accounts of `serverIds` for the open drawer while it shows
// them (useAccountsHeldByDrawer), and lets go when they change or the
// drawer unmounts.
export function useHoldAccountsWhile(serverIds) {
  const { hold } = useAccountsHeldByDrawer();
  const key = (serverIds || []).filter(Boolean).join(" ");
  useEffect(() => {
    if (!key) return undefined;
    hold(key.split(" "));
    return () => hold([]);
  }, [key, hold]);
}

export function useRefreshMyConnections() {
  const queryClient = useQueryClient();
  return useCallback(
    () => queryClient.invalidateQueries({ queryKey: MY_CONNECTIONS_QUERY_KEY }),
    [queryClient],
  );
}

// An error the start ends in before or after the API answered, with the
// API's code when it refused.
export class StartRefused extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

// The POST remains in flight even if its initiating view closes. Remember
// only that the server is busy, not the binding or the authorization reply.
const startFlightsByClient = new WeakMap();
function startFlights(client) {
  const existing = startFlightsByClient.get(client);
  if (existing) return existing;
  const pending = new Set();
  const listeners = new Set();
  const flights = {
    has: (key) => pending.has(key),
    set(key, waiting) {
      if (waiting) pending.add(key);
      else pending.delete(key);
      listeners.forEach((listener) => listener());
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
  startFlightsByClient.set(client, flights);
  return flights;
}

const startFlightKey = (orgId, viewerId, serverId) =>
  JSON.stringify([orgId, viewerId, serverId]);

// Starts the sign-in of the reader's own account on one server, only from a
// click: POSTs the row's start_url (checked to lie on the API's connect
// routes) with the browser's credentials, so the API's sign-in cookie is
// kept for the callback, then follows the authorize URL only where
// authorizeTarget accepts it. A binding, from a gateway connect link, goes
// as it came; the API refuses one made for someone else. Not a React Query
// mutation on purpose: a mutation keeps its variables, the binding included,
// in the query client's cache.
export function useStartConnect(scope, serverId) {
  const queryClient = useQueryClient();
  const flights = startFlights(queryClient);
  const { currentOrganizationId } = useOrganization();
  const { user } = useSafeAuthContext();
  const viewerId = user?.id;
  const [pending, setPending] = useState(null);
  const flight = useRef(null);
  const waitingForServer = useSyncExternalStore(flights.subscribe, () =>
    Boolean(
      scope !== null &&
        serverId &&
        flights.has(startFlightKey(currentOrganizationId, viewerId, serverId)),
    ),
  );
  useLayoutEffect(() => {
    setPending(null);
    const resume = (event) => {
      if (!event.persisted) return;
      flight.current = null;
      setPending(null);
    };
    window.addEventListener("pageshow", resume);
    return () => {
      window.removeEventListener("pageshow", resume);
      flight.current = null;
    };
  }, [currentOrganizationId, scope, viewerId]);
  const start = useCallback(
    async (connection, binding, { mode, beforeNavigate, mayLeave } = {}) => {
      const id = connection?.server_id;
      const key = startFlightKey(currentOrganizationId, viewerId, id);
      if (scope === null || flight.current || flights.has(key)) return;
      const target = serverStartTarget(connection?.start_url, id);
      if (!target) {
        throw new StartRefused(
          "not_startable",
          "A sign-in cannot start for this server here.",
        );
      }
      const request = {};
      flight.current = request;
      flights.set(key, true);
      setPending(id);
      let navigating = false;
      try {
        const body = { ...(binding && { binding }), ...(mode && { mode }) };
        let data;
        try {
          // The organization's shared start is one explicit request: bound it
          // and keep the auth-refresh interceptor from sending it again.
          ({ data } = await axios.post(target, body, {
            withCredentials: true,
            ...(mode === "shared" && { timeout: 30000, _retry: true }),
          }));
        } catch (err) {
          if (flight.current !== request) return;
          throw new StartRefused(
            typeof err?.code === "string" ? err.code : "",
            typeof err?.message === "string" ? err.message : "",
          );
        }
        if (flight.current !== request) return;
        const next = authorizeTarget(data?.result?.authorize_url);
        if (!next) {
          throw new StartRefused(
            "authorize_url_refused",
            "The server's sign-in page cannot be opened from this console.",
          );
        }
        if (mayLeave) {
          const leaves = await mayLeave(signInHosts(next));
          if (!leaves || flight.current !== request) return;
        }
        beforeNavigate?.();
        openSignIn(next);
        // A departure is still busy until the browser leaves or resumes this entry.
        navigating = Boolean(beforeNavigate);
      } finally {
        flights.set(key, false);
        if (!navigating && flight.current === request) {
          flight.current = null;
          setPending(null);
        }
      }
    },
    [currentOrganizationId, flights, scope, viewerId],
  );
  return { start, pending: pending ?? (waitingForServer ? serverId : null) };
}
