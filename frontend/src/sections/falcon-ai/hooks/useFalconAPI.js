import axiosInstance, { endpoints } from "src/utils/axios";
import { useQuery } from "@tanstack/react-query";

export async function fetchConversations({
  limit = 20,
  offset = 0,
  search = "",
} = {}) {
  const params = new URLSearchParams();
  params.set("limit", limit);
  params.set("offset", offset);
  if (search) params.set("search", search);
  const { data } = await axiosInstance.get(
    `${endpoints.falconAI.conversations}?${params.toString()}`,
  );
  return data;
}

export async function createConversation(title, contextPage, options = {}) {
  const { data } = await axiosInstance.post(
    endpoints.falconAI.conversations,
    {
      title,
      context_page: contextPage,
      // `hidden: true` flags an internal conversation (e.g. the Error Feed "Fix"
      // tab's RCA runs) so it stays out of Falcon's user-facing chat-history list.
      // `hidden` is a contracted ConversationCreateRequest field (boolean).
      ...(options.hidden ? { hidden: true } : {}),
    },
    { falconSubmissionId: options.submissionId },
  );
  return data;
}

export async function getConversation(id) {
  const { data } = await axiosInstance.get(endpoints.falconAI.conversation(id));
  return data;
}

export async function renameConversation(id, title) {
  const { data } = await axiosInstance.patch(
    endpoints.falconAI.conversation(id),
    { title },
  );
  return data;
}

export async function deleteConversation(id) {
  await axiosInstance.delete(endpoints.falconAI.conversation(id));
}

export async function submitFeedback(messageId, feedback) {
  await axiosInstance.post(endpoints.falconAI.feedback(messageId), {
    feedback,
  });
}

// ---------- Stream status (reconnection support) ----------

export async function checkStreamStatus(conversationId) {
  const { data } = await axiosInstance.get(
    endpoints.falconAI.conversation(conversationId) + "stream-status/",
  );
  return data;
}

// ---------- Connector CRUD ----------

export async function fetchConnectors() {
  const hasConnectorCatalogEndpoint = Boolean(
    endpoints.gateway?.connectorCatalog,
  );
  const hasOrgConfigEndpoint = Boolean(endpoints.gateway?.orgConfig?.active);

  const settled = await Promise.allSettled([
    hasConnectorCatalogEndpoint
      ? axiosInstance.get(endpoints.gateway.connectorCatalog, {
          params: { connected: "true", limit: 200 },
        })
      : Promise.resolve(null),
    axiosInstance.get(endpoints.falconAI.connectors),
    hasOrgConfigEndpoint
      ? axiosInstance.get(endpoints.gateway.orgConfig.active)
      : Promise.resolve(null),
  ]);

  const [gatewayRes, legacyRes, orgConfigRes] = settled;
  const gatewayFailed =
    hasConnectorCatalogEndpoint && gatewayRes.status === "rejected";
  const legacyFailed = legacyRes.status === "rejected";
  const orgConfigFailed =
    hasOrgConfigEndpoint && orgConfigRes.status === "rejected";

  const gatewayRaw =
    hasConnectorCatalogEndpoint && gatewayRes.status === "fulfilled"
      ? gatewayRes.value?.data?.results || gatewayRes.value?.data || []
      : [];
  const legacyRaw =
    legacyRes.status === "fulfilled"
      ? legacyRes.value?.data?.results || legacyRes.value?.data || []
      : [];
  const customServers =
    hasOrgConfigEndpoint && orgConfigRes.status === "fulfilled"
      ? orgConfigRes.value?.data?.result?.config?.mcp?.servers ||
        orgConfigRes.value?.data?.config?.mcp?.servers ||
        null
      : null;

  const anySucceeded =
    (hasConnectorCatalogEndpoint && gatewayRes.status === "fulfilled") ||
    legacyRes.status === "fulfilled" ||
    (hasOrgConfigEndpoint && orgConfigRes.status === "fulfilled");

  if (!anySucceeded) {
    throw (
      (gatewayFailed ? gatewayRes.reason : null) ||
      (legacyFailed ? legacyRes.reason : null) ||
      (orgConfigFailed ? orgConfigRes.reason : null)
    );
  }

  const partial = gatewayFailed || legacyFailed || orgConfigFailed;
  const catalogUnsupported = !hasConnectorCatalogEndpoint;

  const merged = [];
  const seen = new Set();
  for (const app of Array.isArray(gatewayRaw) ? gatewayRaw : []) {
    if (!app) continue;
    const primaryServer = Array.isArray(app.servers)
      ? app.servers.find((s) => s?.connected) || app.servers[0]
      : null;
    const id = primaryServer?.server_id || app.id;
    const name = app.name || id;
    if (!id || seen.has(id)) continue;
    seen.add(id);
    if (Array.isArray(app.servers)) {
      for (const srv of app.servers) {
        if (srv?.server_id) seen.add(srv.server_id);
      }
    }
    seen.add(String(name).toLowerCase());
    merged.push({
      id,
      name,
      is_active: app.connected !== false,
      is_verified: Boolean(app.connected ?? primaryServer?.connected ?? true),
      source: "gateway",
    });
  }
  if (customServers && typeof customServers === "object") {
    for (const [serverId, cfg] of Object.entries(customServers)) {
      if (!serverId || seen.has(serverId) || cfg?.enabled === false) continue;
      const name = cfg?.name || cfg?.display_name || serverId;
      seen.add(serverId);
      seen.add(String(name).toLowerCase());
      merged.push({
        id: serverId,
        name,
        is_active: true,
        is_verified: true,
        source: "gateway",
      });
    }
  }
  for (const conn of Array.isArray(legacyRaw) ? legacyRaw : []) {
    if (!conn) continue;
    const key = conn.id;
    const nameKey = String(conn.name || "").toLowerCase();
    if ((key && seen.has(key)) || (nameKey && seen.has(nameKey))) continue;
    if (key) seen.add(key);
    if (nameKey) seen.add(nameKey);
    merged.push(conn);
  }
  return { status: true, results: merged, partial, catalogUnsupported };
}

export const falconAIQueryKeys = {
  connector: (id) => ["falcon-ai", "connector", id],
};

export async function getConnector(id) {
  const { data } = await axiosInstance.get(endpoints.falconAI.connector(id));
  return data?.result || data;
}

export function useConnector(id, options = {}) {
  const { enabled = true, ...queryOptions } = options;

  return useQuery({
    queryKey: falconAIQueryKeys.connector(id),
    queryFn: () => getConnector(id),
    enabled: Boolean(id) && enabled,
    ...queryOptions,
  });
}

export async function createConnector(payload) {
  const { data } = await axiosInstance.post(
    endpoints.falconAI.connectors,
    payload,
  );
  return data;
}

export async function updateConnector(id, payload) {
  const { data } = await axiosInstance.patch(
    endpoints.falconAI.connector(id),
    payload,
  );
  return data;
}

export async function deleteConnector(id) {
  await axiosInstance.delete(endpoints.falconAI.connector(id));
}

export async function testConnector(id) {
  const { data } = await axiosInstance.post(
    endpoints.falconAI.connectorTest(id),
  );
  return data;
}

export async function discoverConnectorTools(id) {
  const { data } = await axiosInstance.post(
    endpoints.falconAI.connectorDiscover(id),
  );
  return data;
}

export async function authenticateConnector(id) {
  const { data } = await axiosInstance.post(
    endpoints.falconAI.connectorAuth?.(id) ||
      `${endpoints.falconAI.connector(id)}authenticate/`,
    undefined,
    { withCredentials: true },
  );
  return data;
}

export async function updateConnectorTools(id, enabledToolNames) {
  const { data } = await axiosInstance.patch(
    endpoints.falconAI.connectorTools(id),
    { enabled_tool_names: enabledToolNames },
  );
  return data;
}

// ---------- Skill CRUD ----------

export async function listSkills() {
  const { data } = await axiosInstance.get(endpoints.falconAI.skills);
  return data;
}

export async function createSkill(payload) {
  const { data } = await axiosInstance.post(endpoints.falconAI.skills, payload);
  return data;
}

export async function updateSkill(id, payload) {
  const { data } = await axiosInstance.patch(
    endpoints.falconAI.skill(id),
    payload,
  );
  return data;
}

export async function getSkill(id) {
  const { data } = await axiosInstance.get(endpoints.falconAI.skill(id));
  return data;
}

export async function deleteSkill(id) {
  await axiosInstance.delete(endpoints.falconAI.skill(id));
}

// ---------- File Upload ----------

export async function uploadFile(file) {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await axiosInstance.post(
    endpoints.falconAI.fileUpload,
    formData,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data;
}
