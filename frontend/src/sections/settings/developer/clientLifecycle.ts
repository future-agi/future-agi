import type { ClientRegistryEntry } from "src/api/developer/clientLibraries";

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
] as const;

export const UNIDENTIFIED_CLIENT_TOOLTIP =
  "Older SDK releases, other Future AGI tools or your own HTTP code. Update the SDK to see which client this is.";

/**
 * Format an ISO calendar date (`YYYY-MM-DD`) without shifting by local timezone
 * (e.g. `2027-06-15` -> `15 Jun 2027`).
 */
export function formatNoticeDate(isoDate: string | null | undefined): string {
  if (!isoDate) return "";
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(isoDate);
  if (!match) return isoDate;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const monthName = MONTHS[month - 1];
  if (!monthName || day < 1 || day > 31) return isoDate;
  return `${day} ${monthName} ${year}`;
}

/**
 * Tooltip copy for rows that represent a group of modules or unmatched traffic.
 */
export function clientSurfaceTooltip(
  clientId: string,
  registry: readonly ClientRegistryEntry[] = [],
): string | null {
  if (clientId === "unidentified") {
    return UNIDENTIFIED_CLIENT_TOOLTIP;
  }
  if (clientId.endsWith("-handwritten")) {
    const entry = registry.find((item) => item.id === clientId);
    if (entry && entry.import_patterns.length > 0) {
      return `Modules: ${entry.import_patterns.join(", ")}`;
    }
  }
  return null;
}
