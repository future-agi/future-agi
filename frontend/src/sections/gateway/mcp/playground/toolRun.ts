// What the answer to one run of a tool says about the tool itself.

export const RUN_UNCONFIRMED = {
  is_error: true,
  code: "mcp_run_unconfirmed",
  error: "The tool may still have run. Check before you try again.",
};

type RequestError = {
  statusCode?: number;
  code?: unknown;
  message?: unknown;
};

// The run API answers 4xx or 503 with its own code only when the tool did not
// run. Every other failure (no answer, a proxy's 502 or 504) leaves it open.
export function didNotRun(error: RequestError | null | undefined): boolean {
  const { statusCode, code } = error ?? {};
  return (
    typeof code === "string" &&
    typeof statusCode === "number" &&
    ((statusCode >= 400 && statusCode < 500) || statusCode === 503)
  );
}
