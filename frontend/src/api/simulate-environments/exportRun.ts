import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import { exportRunResults } from "./runAnalytics";

const EXPORT_FAILED = "Run export could not be generated";

export type RunExportFormat = "csv" | "rlds_jsonl" | "sft_jsonl";

interface RunExport {
  /** What the calls table shows: its search and filters. */
  query: object | null;
  format: RunExportFormat;
}

const textOf = (value: unknown): string =>
  typeof value === "string" ? value.trim() : "";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;

// Older engines have no Blob.text().
const blobText = (blob: Blob): Promise<string> =>
  typeof blob.text === "function"
    ? blob.text()
    : new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result ?? ""));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(blob);
      });

async function exportErrorMessage(error: unknown): Promise<string> {
  if (!isRecord(error)) return EXPORT_FAILED;
  const response = isRecord(error.response) ? error.response : null;
  let data = response?.data;
  try {
    if (data instanceof Blob) data = JSON.parse(await blobText(data));
  } catch {
    return EXPORT_FAILED;
  }
  const sent = isRecord(data)
    ? textOf(data.detail || data.message || data.error)
    : "";
  return (
    sent ||
    textOf(error.detail || error.error) ||
    // An Error's own message is the client's wording, not the server's.
    (error instanceof Error ? "" : textOf(error.message)) ||
    EXPORT_FAILED
  );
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
    onError: async (error) => {
      enqueueSnackbar(await exportErrorMessage(error), { variant: "error" });
    },
    meta: { errorHandled: true },
  });
}
