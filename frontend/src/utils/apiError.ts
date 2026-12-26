type ApiErrorData = Record<string, unknown>;

const isObject = (value: unknown): value is ApiErrorData =>
  typeof value === "object" && value !== null;

export const isBlob = (value: unknown): value is Blob =>
  typeof Blob !== "undefined" && value instanceof Blob;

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

/**
 * The JSON object a Blob holds, or null when it holds anything else. A request
 * sent with `responseType: "blob"` gets its error body as a Blob too.
 */
export async function readJsonBlob(blob: Blob): Promise<ApiErrorData | null> {
  try {
    const parsed: unknown = JSON.parse(await blobText(blob));
    return isObject(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * The response body a failed request carries. The app's axios rejects with the
 * body spread onto the error and no `response`, so reading `response.data`
 * alone finds nothing; an error that skipped the interceptor still has one.
 */
export function getApiErrorData(error: unknown): ApiErrorData {
  if (!isObject(error)) return {};
  const body = isObject(error.response) ? error.response.data : undefined;
  return isObject(body) && !isBlob(body) ? body : error;
}

/** The HTTP status of a failed request, or null when it got no response. */
export function getApiErrorStatus(error: unknown): number | null {
  if (!isObject(error)) return null;
  const status =
    error.statusCode ??
    (isObject(error.response) ? error.response.status : undefined);
  return typeof status === "number" ? status : null;
}

/**
 * The first text the body has under `keys`, else the error's own message, else
 * an empty string.
 */
export function getApiErrorText(
  error: unknown,
  keys: string[] = ["message", "detail"],
): string {
  const data = getApiErrorData(error);
  const own = isObject(error) ? error.message : undefined;
  const text = [...keys.map((key) => data[key]), own].find(
    (value): value is string => typeof value === "string" && !!value.trim(),
  );
  return text?.trim() ?? "";
}
