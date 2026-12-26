import { parseMember, virtualServerRows } from "../virtual/virtualServers";

const NAMED = 3;

// The titles of the virtual servers that have this server, also by an account of it.
export function virtualServersWith(mcp, serverId) {
  return virtualServerRows(mcp)
    .filter((row) =>
      row.members.some(
        (id) => typeof id === "string" && parseMember(id).server === serverId,
      ),
    )
    .map((row) => row.title);
}

// The question before a server is removed. Removing it changes no virtual server: its
// name stays a member there.
export function removeServerMessage(serverId, usedBy = []) {
  const message = `This removes "${serverId}" from the saved configuration and revokes its stored credentials.`;
  if (!usedBy.length) return message;
  const one = usedBy.length === 1;
  const more = usedBy.length - NAMED;
  const names = usedBy
    .slice(0, NAMED)
    .map((title) => `"${title}"`)
    .join(", ");
  return `${message} The virtual ${one ? "server" : "servers"} ${names}${more > 0 ? ` and ${more} more` : ""} ${one ? "has it and stops" : "have it and stop"} serving its tools. Its name stays there, so a new server with this ID would be served at once.`;
}
