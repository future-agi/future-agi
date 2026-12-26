import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { getApiErrorData } from "src/utils/apiError";

import { exportRunResults } from "./runAnalytics";

const EXPORT_FAILED = "Run export could not be generated";

export type RunExportFormat = "csv" | "rlds_jsonl" | "sft_jsonl";

interface RunExport {
  /** What the calls table shows: its search and filters. */
  query: object | null;
  format: RunExportFormat;
}

function exportErrorMessage(error: unknown): string {
  const data = getApiErrorData(error);
  // An Error's own message is the client's wording, not the server's.
  const message =
    data === error && error instanceof Error ? undefined : data.message;
  const sent = [data.detail, message, data.error].find(
    (text): text is string => typeof text === "string" && !!text.trim(),
  );
  return sent?.trim() || EXPORT_FAILED;
}

/**
 * Downloads a run's calls in one of the export formats. The outcome is toasted
 * from here, so it is still said when the person has left the run's page.
 */
export function useExportRunResults(executionId: string) {
  return useMutation({
    mutationFn: ({ query, format }: RunExport) =>
      exportRunResults(executionId, query, { format }),
    networkMode: "always",
    onSuccess: () => {
      enqueueSnackbar("Run export downloaded", { variant: "success" });
    },
    onError: (error) => {
      enqueueSnackbar(exportErrorMessage(error), { variant: "error" });
    },
    meta: { errorHandled: true },
  });
}
