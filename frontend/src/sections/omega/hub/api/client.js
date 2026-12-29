// The Hub's thin layer over the app's own axios instance (SPEC §14.2: the
// default export of src/utils/axios.js, with its session and refresh). It
// turns the app's rejected value into one HubApiError shape.
import axios from "src/utils/axios";

export class HubApiError extends Error {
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

// The app's interceptor rejects with `{...response.data, statusCode}`; a
// request that never got a response carries only `message`.
export function toHubError(raw) {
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

async function run(request) {
  try {
    const response = await request();
    return response.data;
  } catch (raw) {
    throw toHubError(raw);
  }
}

const cleanParams = (params = {}) =>
  Object.fromEntries(
    Object.entries(params).filter(
      ([, value]) => value !== undefined && value !== null && value !== "",
    ),
  );

export const hubGet = (url, params) =>
  run(() => axios.get(url, { params: cleanParams(params) }));

// Past the browser's own store, which then keeps this answer instead of the old
// one. An option of fetch(), because a request header for it would have to be
// allowed by a server on another origin.
export const hubGetFresh = (url) =>
  run(() =>
    axios.get(url, { adapter: "fetch", fetchOptions: { cache: "reload" } }),
  );

// A failed answer carries the server's reason as JSON, whatever type was asked
// for; without this it would be lost with the file it stands for.
function reasonOf(text) {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export const hubGetText = (url) =>
  run(() =>
    axios.get(url, {
      responseType: "text",
      transformResponse: [
        (data, _headers, status) => (status >= 400 ? reasonOf(data) : data),
      ],
    }),
  );

// A file's own bytes with their type (a Blob), for a picture that needs the
// signed-in session to load. Asked for as bytes, because a Blob cannot be read
// in time for a failed answer.
export const hubGetBlob = (url) =>
  run(() =>
    axios.get(url, {
      responseType: "arraybuffer",
      transformResponse: [
        (data, headers, status) =>
          status >= 400
            ? reasonOf(new TextDecoder().decode(data))
            : new Blob([data], { type: headers["content-type"] || "" }),
      ],
    }),
  );

export const hubPost = (url, data) => run(() => axios.post(url, data ?? {}));
export const hubPatch = (url, data) => run(() => axios.patch(url, data ?? {}));
export const hubDelete = (url) => run(() => axios.delete(url));

export const hubUpload = (url, formData, onUploadProgress) =>
  run(() => axios.post(url, formData, { onUploadProgress }));
