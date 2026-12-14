import { useConnectAvailability } from "src/api/agents/agentConnect";
import { CATALOG_ITEMS } from "./buildDrawerCatalog";

export const requiresReading = (item) =>
  item?.id === "github" || item?.id === "upload";
const WITHOUT_READING = CATALOG_ITEMS.filter((it) => !requiresReading(it));

/** The ways to connect an agent: the code ones only while agent reading is on, with the note saying why not. */
export default function useConnectWays() {
  const { data, isPending, isError } = useConnectAvailability();
  const readingEnabled = data?.readingEnabled === true;
  const items = readingEnabled && !isError ? CATALOG_ITEMS : WITHOUT_READING;
  const note = isPending
    ? "Checking whether agent reading is available for code connections…"
    : isError
      ? "Code connections are unavailable because agent reading could not be verified."
      : !readingEnabled
        ? "Code connections are unavailable because agent reading is turned off."
        : null;
  return { items, note, pending: isPending };
}
