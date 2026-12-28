// The server checks each address; it names the one it refuses.
const REFUSED = /^allowed_ips:\s+(.+)$/;

/** The server's reason for refusing the addresses, or undefined. */
export function refusedIpsMessage(message) {
  return typeof message === "string" ? message.match(REFUSED)?.[1] : undefined;
}
