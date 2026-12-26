const EGRESS_HOST_LABEL = "[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?";
const EGRESS_HOSTNAME_PATTERN = new RegExp(
  `^${EGRESS_HOST_LABEL}(?:\\.${EGRESS_HOST_LABEL})+$`,
);

/**
 * Parse comma/newline-separated customer egress hostnames.
 * Schemes, paths, and other obviously malformed values are ignored; backend validation remains
 * authoritative for private/reserved hosts and the resolved Daytona egress cap.
 */
export function parseEgressDomains(input?: string | null): string[] {
  if (typeof input !== "string") return [];

  const domains = new Set<string>();
  for (const value of input.split(/[,\n]/)) {
    const domain = value.trim().toLowerCase().replace(/\.$/, "");
    if (!domain || domain.length > 253 || !EGRESS_HOSTNAME_PATTERN.test(domain))
      continue;
    domains.add(domain);
  }
  return Array.from(domains).sort();
}
