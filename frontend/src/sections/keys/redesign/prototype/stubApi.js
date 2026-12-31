import { AxiosError } from "axios";
import { endpoints } from "src/utils/axios";
import { keyStatus, ORGANIZATION_KEYS } from "../keyFilters";
import {
  SAMPLE_PEOPLE,
  SAMPLE_WORKSPACES,
  sampleId,
  sampleKeys,
} from "./sampleKeys";

/** What `?state=` can ask for. */
export const STATES = [
  "loading",
  "empty",
  "no-results",
  "error",
  "create-error",
  "copy-error",
];

const option = ({ id, name }) => ({ value: id, label: name });

const FILTER_OPTIONS = {
  created_by: SAMPLE_PEOPLE.map(option),
  workspace: [
    ...SAMPLE_WORKSPACES.map(option),
    { value: ORGANIZATION_KEYS, label: "Organization" },
  ],
};

const matches = (key, { search, created_by, status, workspace }) =>
  (!search || key.key_name.toLowerCase().includes(search.toLowerCase())) &&
  (!created_by || key.creator?.id === created_by) &&
  (!status || keyStatus(key) === status) &&
  (!workspace || (key.workspace?.id ?? ORGANIZATION_KEYS) === workspace);

const compareBy =
  ({ sort_field = "created_at", sort_order = "desc" }) =>
  (a, b) => {
    const order = String(a[sort_field] ?? "").localeCompare(
      String(b[sort_field] ?? ""),
    );
    return sort_order === "asc" ? order : -order;
  };

const mask = (value) => `${value.slice(0, 4)}**********${value.slice(-4)}`;

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * The key endpoints, in memory, as an axios adapter: no request leaves the
 * page. Filters the real list API lacks are answered here as it would need to.
 */
export function createStubAdapter({ state = null, delay = 250 } = {}) {
  let keys = state === "empty" ? [] : sampleKeys();
  let made = 0;
  // Fails once, so Retry can be seen to work; reloading brings it back.
  let failList = state === "error";
  let failCreate = state === "create-error";

  const list = (params) => {
    const found = keys
      .filter((key) => matches(key, params))
      .sort(compareBy(params));
    const { current_page_index: page = 0, page_size: size = 25 } = params;
    return {
      metadata: {
        total_rows: found.length,
        total_pages: Math.ceil(found.length / size),
        page_number: page,
        page_size: size,
        filter_options: FILTER_OPTIONS,
      },
      table: found
        .slice(page * size, (page + 1) * size)
        .map(({ creator, ...key }) => ({
          ...key,
          created_by: creator?.name ?? null,
          is_expired: keyStatus(key) === "expired",
        })),
    };
  };

  const create = ({ key_name, scope = "full", expires_at = null }) => {
    made += 1;
    const tail = String(9000 + made);
    const id = sampleId(tail);
    const apiKey = `demo-api-key-not-real-${tail}`;
    const secretKey = `demo-secret-key-not-real-${tail}`;
    keys = [
      {
        id,
        key_name,
        api_key: mask(apiKey),
        secret_key: `****${tail}`,
        creator: SAMPLE_PEOPLE[0],
        workspace: SAMPLE_WORKSPACES[0],
        created_at: new Date().toISOString(),
        expires_at,
        enabled: true,
        can_switch: true,
        type: "user",
        scope,
      },
      ...keys,
    ];
    return {
      key_id: id,
      key_name,
      api_key: apiKey,
      secret_key: secretKey,
      masked_api_key: mask(apiKey),
      masked_secret_key: mask(secretKey),
      expires_at,
    };
  };

  const change = (id, patch) => {
    keys = keys.map((key) => (key.id === id ? { ...key, ...patch } : key));
    return "Done";
  };

  return async (config) => {
    const respond = (status, data) => {
      const response = {
        status,
        statusText: "",
        headers: {},
        config,
        request: null,
        data,
      };
      if (status < 400) return response;
      const code =
        status < 500 ? AxiosError.ERR_BAD_REQUEST : AxiosError.ERR_BAD_RESPONSE;
      throw new AxiosError(
        `Sample ${status}`,
        code,
        config,
        null,
        /** @type {any} */ (response),
      );
    };
    const ok = (result) => respond(200, { status: true, result });
    const body =
      typeof config.data === "string"
        ? JSON.parse(config.data)
        : config.data ?? {};

    await wait(delay);
    switch (config.url) {
      case endpoints.keys.getKeys:
        if (state === "loading") return new Promise(() => {});
        if (failList) {
          failList = false;
          return respond(500, { status: false });
        }
        return ok(list(config.params ?? {}));
      case endpoints.keys.generateSecretKey:
        if (failCreate) {
          failCreate = false;
          return respond(500, { status: false });
        }
        if (keys.some((key) => key.key_name === body.key_name))
          return respond(400, {
            status: false,
            result: "Keys with this already name exists.",
          });
        return ok(create(body));
      case endpoints.keys.enableKey:
        return ok(change(body.key_id, { enabled: true }));
      case endpoints.keys.disablekey:
        return ok(change(body.key_id, { enabled: false }));
      case endpoints.keys.deleteKey:
        keys = keys.filter((key) => key.id !== body.key_id);
        return ok("Done");
      default:
        return respond(404, { status: false, result: "Not in the sample API" });
    }
  };
}
