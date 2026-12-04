import { useConnectAvailability } from "src/api/agents/agentConnect";
import { CATALOG_ITEMS } from "./buildDrawerCatalog";

export const requiresReading = (item) =>
  item?.id === "github" || item?.id === "upload";
const WITHOUT_READING = CATALOG_ITEMS.filter((it) => !requiresReading(it));

/**
 * Shared agent-reading availability state for the Build environment catalog
 * (used by both the slide-over drawer and the inline empty-tab view).
 */
export function useCatalogAvailability() {
  const {
    data: connectAvailability,
    isPending: availabilityPending,
    isError: availabilityError,
  } = useConnectAvailability();
  const readingEnabled = connectAvailability?.readingEnabled === true;
  const availableItems =
    readingEnabled && !availabilityError ? CATALOG_ITEMS : WITHOUT_READING;
  const availabilityNote = availabilityPending
    ? "Checking whether agent reading is available for code connections…"
    : availabilityError
      ? "Code connections are unavailable because agent reading could not be verified."
      : !readingEnabled
        ? "Code connections are unavailable because agent reading is turned off."
        : null;

  return {
    availableItems,
    availabilityNote,
    availabilityPending,
  };
}
