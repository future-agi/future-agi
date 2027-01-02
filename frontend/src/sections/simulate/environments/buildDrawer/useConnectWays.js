import { useConnectAvailability } from "src/api/agents/agentConnect";
import { CATALOG_ITEMS } from "./buildDrawerCatalog";

export const requiresReading = (item) =>
  item?.id === "github" || item?.id === "upload";
const WITHOUT_READING = CATALOG_ITEMS.filter((it) => !requiresReading(it));

export const READING_PENDING_NOTE =
  "Checking whether agent reading is available for code connections…";
export const READING_ERROR_NOTE =
  "Code connections are unavailable because agent reading could not be verified.";
export const READING_OFF_NOTE =
  "Code connections are unavailable because agent reading is turned off.";
// Self-hosted installs ship with agent reading off; tell the operator the switch.
export const READING_OFF_OPERATOR_HINT =
  "An admin of a self-hosted install can turn it on by setting HARNESS_AGENT_READING_ENABLED=true on the backend and restarting it.";

export function connectAvailabilityNote({
  isPending,
  isError,
  readingEnabled,
}) {
  if (isPending) return READING_PENDING_NOTE;
  if (isError) return READING_ERROR_NOTE;
  if (!readingEnabled) return READING_OFF_NOTE;
  return null;
}

/** The ways to connect an agent: the code ones only while agent reading is on, with the note saying why not. */
export default function useConnectWays({ enabled = true } = {}) {
  const { data, isPending, isError } = useConnectAvailability({ enabled });
  const readingEnabled = data?.readingEnabled === true;
  const items = readingEnabled && !isError ? CATALOG_ITEMS : WITHOUT_READING;
  const note = connectAvailabilityNote({ isPending, isError, readingEnabled });
  const operatorHint =
    !isPending && !isError && !readingEnabled
      ? READING_OFF_OPERATOR_HINT
      : null;
  return { items, note, operatorHint, pending: isPending };
}
