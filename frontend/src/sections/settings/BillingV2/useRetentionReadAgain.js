import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { getHttpStatus } from "./retentionConstants";

const RETENTION_KEY = ["v2-retention"];
const NOT_CERTAIN =
  "No clear answer came, so it is not certain that this was saved.";

/**
 * The server refused a change, so nothing was saved. A change without an
 * answer, or with an error of the server itself, can be saved all the same.
 */
export function wasRefused(error) {
  const status = getHttpStatus(error);
  return status >= 400 && status < 500;
}

/**
 * `readAgain` reads the retention settings, and what they cost, after a change.
 * `readWhatIsSaved` does so after a change without a clear answer, and says it.
 */
export function useRetentionReadAgain() {
  const queryClient = useQueryClient();
  const readAgain = () => {
    queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
    queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
    return queryClient.invalidateQueries({ queryKey: RETENTION_KEY });
  };
  const readWhatIsSaved = async () => {
    await readAgain();
    const unread = queryClient.getQueryState(RETENTION_KEY)?.status === "error";
    enqueueSnackbar(
      `${NOT_CERTAIN} ${unread ? "Reload the page to see what is saved." : "The table shows what is saved now."}`,
      { variant: "warning" },
    );
  };
  return { readAgain, readWhatIsSaved };
}
