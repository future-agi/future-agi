/* The Keys page. No value here opens anything. The filters and a key's
   workspace are answered as the backend would need to. */
import {
  KEY_STATUSES,
  keyStatus,
  ORGANIZATION_KEYS,
} from "src/sections/keys/list/keyFilters";
import { DAY, ago, newId, nowIso, uid } from "../ids";
import { on, reply } from "../router";
import { ME, PEOPLE, WORKSPACE } from "./account";

const WORKSPACES = [
  { id: WORKSPACE.id, name: WORKSPACE.display_name },
  { id: uid("workspace:voice"), name: "Voice agents" },
  { id: uid("workspace:sandbox"), name: "Sandbox" },
];
const [home, voice, sandbox] = WORKSPACES;
const { priya, marcus } = PEOPLE;

// Name, creator, workspace, created (days ago), then what differs from an
// active personal key with full access and no expiry.
const ROWS = [
  ["Store support production", ME, home, 2],
  ["Store support staging", ME, home, 9, { expires_at: ago(-21 * DAY) }],
  ["Trace dashboard", priya, home, 14, { scope: "observe:read" }],
  ["Nightly evaluations", priya, voice, 20, { scope: "evaluations:run" }],
  ["Hotel booking desk", marcus, voice, 34],
  ["Hotel booking load test", marcus, voice, 41, { enabled: false }],
  ["Demo laptop", ME, sandbox, 58, { expires_at: ago(3 * DAY) }],
  ["Conference demo", priya, sandbox, 75, { expires_at: ago(40 * DAY) }],
  ["Notebook experiments", marcus, sandbox, 90, { enabled: false }],
  ["Editor assistant", ME, sandbox, 96, { type: "mcp" }],
  ["system_org_key", null, null, 120, { type: "system" }],
];

const mask = (value) => `${value.slice(0, 4)}**********${value.slice(-4)}`;

let keys = ROWS.map(([key_name, creator, workspace, age, extra], index) => {
  const tail = String(index + 1).padStart(4, "0");
  return {
    id: uid(`key:${key_name}`),
    key_name,
    api_key: mask(`demo-${tail}`),
    secret_key: `****${tail}`,
    creator,
    workspace,
    created_at: ago(age * DAY),
    expires_at: null,
    enabled: true,
    can_switch: true,
    type: "user",
    scope: "full",
    retired_at: null,
    ...extra,
  };
});

const option = ({ id, name }) => ({ value: id, label: name });
const FILTER_OPTIONS = {
  created_by: Object.values(PEOPLE).map(option),
  status: KEY_STATUSES.map(({ value, label }) => ({ value, label })),
  workspace: [
    ...WORKSPACES.map(option),
    { value: ORGANIZATION_KEYS, label: "Organization" },
  ],
};

const matches = (key, { search, type, created_by, status, workspace }) =>
  (!search || key.key_name.toLowerCase().includes(search.toLowerCase())) &&
  (!type || key.type === type) &&
  (!created_by || key.creator?.id === created_by) &&
  (!status || keyStatus(key) === status) &&
  (!workspace || (key.workspace?.id ?? ORGANIZATION_KEYS) === workspace);

const list = ({ query }) => {
  const by = query.sort_field || "created_at";
  const way = query.sort_order === "asc" ? 1 : -1;
  const found = keys
    .filter((key) => matches(key, query))
    .sort(
      (a, b) => way * String(a[by] ?? "").localeCompare(String(b[by] ?? "")),
    );
  const page = Number(query.current_page_index) || 0;
  const size = Number(query.page_size) || 20;
  return {
    status: true,
    result: {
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
    },
  };
};

const create = ({ body }) => {
  if (keys.some((key) => key.key_name === body.key_name))
    return reply(400, {
      status: false,
      result: "Keys with this already name exists.",
    });
  const id = newId("key");
  const apiKey = `demo-api-key-not-real-${id.slice(-4)}`;
  const secretKey = `demo-secret-key-not-real-${id.slice(-4)}`;
  const expires_at = body.expires_at ?? null;
  keys = [
    {
      id,
      key_name: body.key_name,
      api_key: mask(apiKey),
      secret_key: `****${id.slice(-4)}`,
      creator: ME,
      workspace: home,
      created_at: nowIso(),
      expires_at,
      enabled: true,
      can_switch: true,
      type: body.type ?? "user",
      scope: body.scope ?? "full",
      retired_at: null,
    },
    ...keys,
  ];
  return {
    status: true,
    result: {
      key_id: id,
      key_name: body.key_name,
      api_key: apiKey,
      secret_key: secretKey,
      masked_api_key: mask(apiKey),
      masked_secret_key: mask(secretKey),
      expires_at,
    },
  };
};

const change =
  (enabled) =>
  ({ body }) => {
    keys = keys.map((key) =>
      key.id === body.key_id ? { ...key, enabled } : key,
    );
    return { status: true, result: "Done" };
  };

export const keyRoutes = [
  on("get /accounts/key/get_secret_keys/", list),
  on("post /accounts/key/generate_secret_key/", create),
  on("post /accounts/key/enable_key/", change(true)),
  on("post /accounts/key/disable_key/", change(false)),
  on("delete /accounts/key/delete_secret_key/", ({ body }) => {
    keys = keys.filter((key) => key.id !== body.key_id);
    return { status: true, result: "Done" };
  }),
];
