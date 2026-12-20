// A registry entry carried to the add form ("Use this server"). The registry
// is a catalog only: an approved entry becomes a gateway server when it is
// added on the Servers tab. The Registry tab sends the entry there in the
// navigation state under REGISTRY_PREFILL_STATE, next to ?add=1, so nothing
// is typed twice and no entry value lands in the URL.
import { SERVER_ID_MAX_LENGTH, isServerIdAllowed } from "./serverIdRule";

export const REGISTRY_PREFILL_STATE = "mcpServerFromRegistry";

// A server ID from a reverse-DNS registry name (io.github.acme/weather is
// weather), cut to the server ID rule. Empty when nothing usable is left, so
// the form asks for one instead of offering an ID the save would refuse.
export function serverIdFromRegistryName(name) {
  if (typeof name !== "string") return "";
  const id = (name.split("/").pop() || "")
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^[-_]+/, "")
    .slice(0, SERVER_ID_MAX_LENGTH)
    .replace(/-+$/, "");
  return isServerIdAllowed(id) ? id : "";
}

// The registry says streamable-http; the gateway config says http.
export function serverTransportOf(transport) {
  return transport === "sse" ? "sse" : "http";
}

export function serverPrefillOf(entry) {
  return {
    serverId: serverIdFromRegistryName(entry?.name),
    url: (entry?.remote_url || "").trim(),
    transport: serverTransportOf(entry?.transport),
    registryName: entry?.name || "",
    version: entry?.version || "",
  };
}
