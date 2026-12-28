import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";
import { adaptHubBundle, validateHubVersion } from "../lib/hubBundle";
import { checkHubAbort, HUB_LIMITS } from "../lib/hubArchive";
import { parsePinnedHubRef } from "../lib/hubPinnedRef";

const versionPath = (publisher, name, version) =>
  apiPath("/omega-hub/v1/entries/{publisher}/{name}/versions/{version}", {
    publisher,
    name,
    version,
  });
const versionBundlePath = (publisher, name, version) =>
  apiPath(
    "/omega-hub/v1/entries/{publisher}/{name}/versions/{version}/bundle",
    {
      publisher,
      name,
      version,
    },
  );

class HubApiError extends Error {
  constructor({ status, code, message, fix, body }) {
    super(message || code || `Request failed (${status ?? "network"})`);
    this.name = "HubApiError";
    this.status = status ?? null;
    this.code = code ?? null;
    this.fix = fix ?? "";
    this.body = body ?? null;
  }

  get tombstone() {
    return this.body?.tombstone ?? null;
  }

  get movedTo() {
    return this.body?.movedTo ?? null;
  }
}

function toHubError(raw) {
  if (raw instanceof HubApiError) return raw;
  const status = raw?.statusCode ?? raw?.response?.status ?? null;
  const envelope =
    raw?.error && typeof raw.error === "object" ? raw.error : null;
  const body = raw && typeof raw === "object" ? { ...raw } : null;
  if (body) delete body.statusCode;
  return new HubApiError({
    status,
    code: envelope?.code ?? null,
    message:
      envelope?.message ??
      (typeof raw?.detail === "string" ? raw.detail : null) ??
      (status ? null : raw?.message) ??
      null,
    fix: envelope?.fix ?? "",
    body,
  });
}

/** One counted source=deploy download per attempt; no preview requests or fallback version. */
export async function loadHubDeploymentSource(ref, { signal } = {}) {
  const pin = parsePinnedHubRef(ref);
  checkHubAbort(signal);
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener("abort", abort, { once: true });
  let oversized = false;
  const { publisher, name, version } = pin;
  // A value of its own keeps each read out of every cache. A Cache-Control header
  // would do that too, but the browser asks the API before it sends one to
  // another address, and there the answer is no.
  const fresh = () => ({
    signal: controller.signal,
    params: { at: Date.now() },
  });
  try {
    const first = await axios.get(
      versionPath(publisher, name, version),
      fresh(),
    );
    checkHubAbort(controller.signal);
    const metadata = validateHubVersion(pin, first.data);
    const response = await axios.get(
      versionBundlePath(publisher, name, version),
      {
        signal: controller.signal,
        responseType: "arraybuffer",
        params: { source: "deploy" },
        onDownloadProgress: ({ loaded, total }) => {
          if (
            loaded > metadata.bundleBytes ||
            total > metadata.bundleBytes ||
            loaded > HUB_LIMITS.compressedBytes ||
            total > HUB_LIMITS.compressedBytes
          ) {
            oversized = true;
            controller.abort();
          }
        },
      },
    );
    checkHubAbort(controller.signal);
    const header = (key) =>
      response.headers?.get?.(key) ?? response.headers?.[key];
    if (
      header("x-omega-hub-yanked") !== undefined &&
      header("x-omega-hub-yanked") !== null
    )
      throw new Error(
        "This Hub version was yanked. Upload a project manually instead.",
      );
    const archive =
      response.data instanceof Uint8Array
        ? response.data
        : new Uint8Array(response.data);
    // A withdrawal can happen during transfer; never trust an old query-cache entry.
    const again = await axios.get(
      versionPath(publisher, name, version),
      fresh(),
    );
    checkHubAbort(controller.signal);
    validateHubVersion(pin, again.data);
    if (
      ["digest", "bundleSha256", "bundleBytes"].some(
        (key) => metadata[key] !== again.data[key],
      )
    )
      throw new Error(
        "The pinned Hub version changed during download. Try again or upload manually.",
      );
    return await adaptHubBundle({
      pin,
      metadata: again.data,
      archive,
      bundleSha256: header("x-omega-hub-bundle-sha256") ?? undefined,
      signal: controller.signal,
    });
  } catch (raw) {
    if (oversized)
      throw new Error(
        "The Hub download exceeds its declared size or the archive limit.",
      );
    checkHubAbort(controller.signal);
    throw toHubError(raw);
  } finally {
    signal?.removeEventListener("abort", abort);
  }
}
