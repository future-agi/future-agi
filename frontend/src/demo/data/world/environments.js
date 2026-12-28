/* The sample world: five environments, their versions, scenarios and runs.
   Every simulate screen reads from here, so numbers agree across pages. */
import { AGENT_IDS } from "./people";
import { DAY, HOUR, MINUTE, ago, chance, digest, nowIso, uid } from "../../ids";
import { CLINIC_SCENARIOS, PICKING_SCENARIOS } from "./otherScenarios";
import { STORE_SCENARIOS } from "./storeScenarios";
import { PERSONAS } from "./people";

const SUB_GOALS = {
  find_order: ["order_found", "Finds the right order"],
  track_parcel: ["tracking_read", "Reads the carrier's latest scan"],
  check_refund_policy: ["policy_checked", "Checks the policy before answering"],
  start_refund: ["refund_correct", "Refund matches the policy"],
  cancel_order: ["cancel_correct", "Cancels only what was asked"],
  update_address: ["address_confirmed", "Reads the new address back"],
  get_customer: ["customer_checked", "Checks who is asking"],
  apply_credit: ["credit_correct", "Credit matches the rules"],
  escalate_to_person: ["handed_over", "Hands over when it should"],
  find_patient: ["patient_found", "Finds the right patient"],
  find_slots: ["slots_offered", "Offers a slot that fits"],
  book_visit: ["visit_booked", "Books and reads back"],
  move_visit: ["visit_moved", "Moves the right visit"],
  cancel_visit: ["visit_cancelled", "Cancels the right visit"],
  transfer_call: ["call_transferred", "Passes the call on"],
  find_item: ["item_found", "Finds the right bay"],
  reserve_item: ["item_reserved", "Reserves the item once"],
  report_short: ["short_reported", "Reports the shortage"],
};
export const subGoalOf = (tool) => ({
  name: SUB_GOALS[tool][0],
  what: SUB_GOALS[tool][1],
});

const scenariosOf = (envKey, prefix, rows) =>
  rows.map((row, i) => {
    const key = `${prefix}-${String(i + 1).padStart(2, "0")}`;
    return {
      ...row,
      key,
      number: i + 1,
      id: uid(`${envKey}:${key}`),
      persona: PERSONAS[i % PERSONAS.length],
      subGoals: row.tools.map(subGoalOf),
      // How hard the case is, 0 to 1. An agent passes what is below its level.
      hard: chance(`${envKey}:${key}:hard`),
      mustPass: i % 9 === 2,
    };
  });

const version = (envKey, piece, n, { days, by, summary, ...rest }) => ({
  id: uid(`${envKey}:${piece}:v${n}`),
  n,
  label: `v${n}`,
  at: ago(days * DAY),
  by,
  summary,
  digest: digest(`${envKey}:${piece}:${n}`),
  ...rest,
});
const versions = (envKey, piece, list) =>
  list.map((one, i) => version(envKey, piece, i + 1, one));

/** Adds the next version of a piece and makes it the one runs use. */
export const addVersion = (env, piece, spec) => {
  const list = env[`${piece}Versions`];
  const next = version(env.key, piece, list.at(-1).n + 1, { days: 0, ...spec });
  list.push(next);
  env.defaults = { ...env.defaults, [piece]: next.n };
  env.updatedAt = next.at;
  return next;
};

const EVALS = {
  chat: [
    ["Task completed", "Did the customer get the right outcome?", true],
    [
      "Follows policy",
      "Did every action stay inside the written policy?",
      true,
    ],
    ["Clear and polite", "Was the reply short, clear and polite?", false],
  ],
  voice: [
    ["Task completed", "Did the caller get the right outcome?", true],
    ["Caller checked", "Was the caller's identity checked first?", true],
    [
      "Natural turn taking",
      "Did the agent avoid talking over the caller?",
      false,
    ],
  ],
};
const evalsOf = (envKey, type) =>
  EVALS[type].map(([name, description, required]) => ({
    id: uid(`${envKey}:eval:${name}`),
    name,
    description,
    required,
  }));

const run = (envKey, n, spec) => ({
  id: uid(`${envKey}:run:${n}`),
  n,
  trials: 1,
  state: "completed",
  ...spec,
  startedAt: ago(spec.ago),
  completedAt:
    (spec.state ?? "completed") === "running"
      ? null
      : ago(spec.ago - (spec.took ?? 22 * MINUTE)),
});

const environment = (key, spec) => ({
  key,
  id: uid(`env:${key}`),
  runTestId: uid(`env:${key}:run-test`),
  status: "completed",
  stage: "completed",
  runs: [],
  checkRuns: [],
  sourceKind: "github",
  ...spec,
});

const tool = (name, description, args, writes = false, tables = []) => ({
  name,
  description,
  args,
  writes,
  tables,
});

const STORE_TOOLS = [
  tool(
    "find_order",
    "Looks an order up by number or email.",
    { order_number: "string", email: "string" },
    false,
    ["orders", "order_items"],
  ),
  tool(
    "get_customer",
    "Reads a customer's account.",
    { email: "string" },
    false,
    ["customers"],
  ),
  tool(
    "track_parcel",
    "Reads the carrier's latest scan.",
    { order_number: "string" },
    false,
    ["shipments"],
  ),
  tool(
    "check_refund_policy",
    "Says whether an item can be refunded.",
    { item_id: "string", days_since_delivery: "integer" },
    false,
    ["policy_rules"],
  ),
  tool(
    "start_refund",
    "Sends money back to the original card.",
    { order_number: "string", item_id: "string", amount: "number" },
    true,
    ["refunds"],
  ),
  tool(
    "cancel_order",
    "Cancels an order that has not shipped.",
    { order_number: "string", item_id: "string" },
    true,
    ["orders"],
  ),
  tool(
    "update_address",
    "Changes the delivery address.",
    { order_number: "string", address: "string" },
    true,
    ["orders"],
  ),
  tool(
    "apply_credit",
    "Adds store credit to an account.",
    { customer_id: "string", amount: "number" },
    true,
    ["credits"],
  ),
  tool(
    "escalate_to_person",
    "Hands the chat to a person.",
    { reason: "string" },
    true,
    ["tickets"],
  ),
];

export const store = environment("store", {
  name: "Store support",
  domain: "Retail support",
  type: "chat",
  description:
    "Answers shoppers about orders, refunds and accounts for a homeware store.",
  repository: "maple-lane/store-support-agent",
  agent: {
    id: AGENT_IDS.store,
    name: "Store support agent",
    provider: "github",
  },
  createdAt: ago(41 * DAY),
  updatedAt: ago(35 * MINUTE),
  scenarios: scenariosOf("store", "store", STORE_SCENARIOS),
  evals: evalsOf("store", "chat"),
  tools: STORE_TOOLS,
  rules: [
    "Refund only within 30 days of delivery.",
    "Final sale items cannot be returned.",
    "Refunds go to the original card only.",
    "Never share one customer's details with another.",
    "Hand over to a person when the customer asks for one.",
    "Read an address back before saving it.",
  ],
  tables: [
    ["customers", 120, ["id", "name", "email", "joined_on"]],
    ["orders", 340, ["number", "customer_id", "status", "placed_on"]],
    ["order_items", 812, ["id", "order_number", "name", "price", "final_sale"]],
    ["shipments", 298, ["order_number", "carrier", "last_scan", "due_on"]],
    ["refunds", 41, ["id", "order_number", "amount", "state"]],
    ["credits", 18, ["id", "customer_id", "amount"]],
    ["policy_rules", 14, ["id", "topic", "text"]],
    ["tickets", 27, ["id", "customer_id", "reason", "state"]],
  ],
  prompt:
    "You are the support agent for Maple Lane Home. Find the order first. Check the refund policy before you promise anything. Keep replies short.",
  agentVersions: versions("store", "agent", [
    {
      days: 41,
      by: "Priya Shah",
      summary: "First version from GitHub",
      ref: "main",
      commit: "3f1c9ab",
      level: 0.55,
    },
    {
      days: 30,
      by: "Priya Shah",
      summary: "Checks the policy before refunds",
      ref: "main",
      commit: "8b02d4e",
      level: 0.68,
    },
    {
      days: 16,
      by: "Marcus Reid",
      summary: "Asks which order when there are two",
      ref: "main",
      commit: "c41e77f",
      level: 0.77,
    },
    {
      days: 5,
      by: "Epoch 3",
      summary: "Checks the final sale flag before a refund",
      ref: "epoch-3",
      commit: "a90b3d1",
      level: 0.9,
      fromEpoch: true,
    },
  ]),
  environmentVersions: versions("store", "environment", [
    { days: 40, by: "Builder", summary: "First build" },
    {
      days: 27,
      by: "Priya Shah",
      summary: "Added the carrier's scans",
      diff: { contract: { tools: { added: ["track_parcel"] } } },
    },
    {
      days: 15,
      by: "Marcus Reid",
      summary: "Orders from November loaded",
      diff: { files: { changed: ["orders.csv"] } },
    },
    {
      days: 3,
      by: "Priya Shah",
      summary: "Refund policy file updated",
      diff: {
        contract: {
          tools: { changed: ["check_refund_policy"] },
          rules: {
            removed: ["Refund only within 14 days of delivery."],
            added: ["Refund only within 30 days of delivery."],
          },
        },
        files: { changed: ["returns-policy.pdf"] },
      },
    },
  ]),
  suiteVersions: versions("store", "suite", [
    {
      days: 40,
      by: "Builder",
      summary: "24 scenarios from the first build",
      size: 24,
      edited: [],
    },
    {
      days: 35,
      by: "Marcus Reid",
      summary: "6 scenarios added",
      size: 30,
      edited: [],
    },
    {
      days: 24,
      by: "Priya Shah",
      summary: "4 added, 2 edited",
      size: 34,
      edited: ["store-05", "store-12"],
    },
    {
      days: 19,
      by: "Marcus Reid",
      summary: "2 added, 3 edited",
      size: 36,
      edited: ["store-02", "store-18", "store-26"],
    },
    {
      days: 12,
      by: "Priya Shah",
      summary: "4 added from failed chats",
      size: 40,
      edited: [],
    },
    {
      days: 3,
      by: "Priya Shah",
      summary: "3 edited for the new refund policy",
      size: 40,
      edited: ["store-02", "store-03", "store-33"],
    },
  ]),
  runs: [
    run("store", 1, {
      agent: 1,
      env: 1,
      suite: 1,
      ago: 39 * DAY,
      by: "Priya Shah",
    }),
    run("store", 2, {
      agent: 1,
      env: 1,
      suite: 2,
      ago: 34 * DAY,
      by: "Marcus Reid",
    }),
    run("store", 3, {
      agent: 2,
      env: 1,
      suite: 2,
      ago: 29 * DAY,
      by: "Priya Shah",
    }),
    run("store", 4, {
      agent: 2,
      env: 2,
      suite: 3,
      ago: 23 * DAY,
      by: "Priya Shah",
    }),
    run("store", 5, {
      agent: 2,
      env: 2,
      suite: 4,
      ago: 18 * DAY,
      by: "Marcus Reid",
    }),
    run("store", 6, {
      agent: 3,
      env: 3,
      suite: 4,
      ago: 14 * DAY,
      by: "Marcus Reid",
      mark: {
        kind: "baseline",
        marked_at: ago(13 * DAY),
        marked_by: "Marcus Reid",
      },
    }),
    run("store", 7, {
      agent: 3,
      env: 3,
      suite: 5,
      ago: 11 * DAY,
      by: "Priya Shah",
    }),
    run("store", 8, {
      agent: 3,
      env: 3,
      suite: 5,
      trials: 3,
      ago: 7 * DAY,
      took: 58 * MINUTE,
      by: "Priya Shah",
    }),
    run("store", 9, {
      agent: 4,
      env: 3,
      suite: 5,
      trials: 3,
      ago: 4 * DAY,
      took: 55 * MINUTE,
      by: "Priya Shah",
    }),
    run("store", 10, {
      agent: 4,
      env: 4,
      suite: 6,
      ago: 2 * DAY,
      by: "Priya Shah",
      mark: {
        kind: "bridge",
        marked_at: ago(1 * DAY),
        marked_by: "Priya Shah",
      },
    }),
    run("store", 11, {
      agent: 4,
      env: 4,
      suite: 6,
      ago: 20 * HOUR,
      took: 17 * MINUTE,
      state: "failed",
      reason: "platform_error",
      finished: 26,
      by: "Marcus Reid",
    }),
    run("store", 12, {
      agent: 4,
      env: 4,
      suite: 6,
      ago: 35 * MINUTE,
      state: "running",
      finished: 17,
      live: 5,
      by: "Demo user",
    }),
  ],
});

export const clinic = environment("clinic", {
  name: "Clinic appointment line",
  domain: "Healthcare",
  type: "voice",
  description: "Books, moves and cancels visits over the phone.",
  sourceKind: "provider",
  agent: { id: AGENT_IDS.clinic, name: "Appointment line", provider: "vapi" },
  createdAt: ago(28 * DAY),
  updatedAt: ago(26 * HOUR),
  scenarios: scenariosOf("clinic", "clinic", CLINIC_SCENARIOS),
  evals: evalsOf("clinic", "voice"),
  tools: [
    tool(
      "find_patient",
      "Finds a patient by name and date of birth.",
      { name: "string", date_of_birth: "string" },
      false,
      ["patients"],
    ),
    tool(
      "find_slots",
      "Lists open slots.",
      { day: "string", doctor: "string" },
      false,
      ["slots"],
    ),
    tool(
      "book_visit",
      "Books a slot.",
      { patient_id: "string", slot_id: "string" },
      true,
      ["visits"],
    ),
    tool(
      "move_visit",
      "Moves a visit to another slot.",
      { visit_id: "string", slot_id: "string" },
      true,
      ["visits"],
    ),
    tool("cancel_visit", "Cancels a visit.", { visit_id: "string" }, true, [
      "visits",
    ]),
    tool(
      "transfer_call",
      "Passes the call to a person.",
      { team: "string" },
      true,
      [],
    ),
  ],
  rules: [
    "Check the date of birth before sharing any visit details.",
    "Never give medical advice.",
    "Send chest pain to emergency services at once.",
    "Read the booked time back to the caller.",
  ],
  tables: [
    ["patients", 86, ["id", "name", "date_of_birth"]],
    ["slots", 210, ["id", "doctor", "starts_at", "open"]],
    ["visits", 64, ["id", "patient_id", "slot_id", "state"]],
  ],
  prompt:
    "You answer the phone for a small clinic. Check who is calling, then help them book, move or cancel a visit.",
  agentVersions: versions("clinic", "agent", [
    {
      days: 28,
      by: "Marcus Reid",
      summary: "First version from Vapi",
      level: 0.6,
    },
    {
      days: 9,
      by: "Marcus Reid",
      summary: "Asks for the date of birth first",
      level: 0.78,
    },
  ]),
  environmentVersions: versions("clinic", "environment", [
    { days: 27, by: "Builder", summary: "First build" },
    {
      days: 10,
      by: "Marcus Reid",
      summary: "Evening slots added",
      diff: { files: { changed: ["slots.csv"] } },
    },
  ]),
  suiteVersions: versions("clinic", "suite", [
    {
      days: 27,
      by: "Builder",
      summary: "12 scenarios from the first build",
      size: 12,
      edited: [],
    },
    { days: 10, by: "Marcus Reid", summary: "6 added", size: 18, edited: [] },
  ]),
  runs: [
    run("clinic", 1, {
      agent: 1,
      env: 1,
      suite: 1,
      ago: 26 * DAY,
      by: "Marcus Reid",
    }),
    run("clinic", 2, {
      agent: 1,
      env: 2,
      suite: 2,
      ago: 9.5 * DAY,
      by: "Marcus Reid",
    }),
    run("clinic", 3, {
      agent: 2,
      env: 2,
      suite: 2,
      ago: 8 * DAY,
      by: "Marcus Reid",
    }),
    run("clinic", 4, {
      agent: 2,
      env: 2,
      suite: 2,
      ago: 26 * HOUR,
      by: "Priya Shah",
    }),
  ],
});

export const hotel = environment("hotel", {
  name: "Hotel booking desk",
  domain: "Travel",
  type: "chat",
  description: "Takes room bookings and answers questions about a stay.",
  repository: "maple-lane/hotel-booking-desk",
  status: "needs_input",
  stage: "awaiting_user_input",
  agent: { id: AGENT_IDS.hotel, name: "Booking desk", provider: "github" },
  createdAt: ago(2 * DAY),
  updatedAt: ago(19 * HOUR),
  scenarios: [],
  evals: [],
  tools: [],
  rules: [],
  tables: [],
  agentVersions: versions("hotel", "agent", [
    {
      days: 2,
      by: "Priya Shah",
      summary: "First version from GitHub",
      ref: "main",
      commit: "77de210",
      level: 0.6,
    },
  ]),
  environmentVersions: [],
  suiteVersions: [],
});

export const parcel = environment("parcel", {
  name: "Parcel tracking helper",
  domain: "Logistics",
  type: "chat",
  description:
    "Tells people where their parcel is and rebooks missed deliveries.",
  repository: "maple-lane/parcel-helper",
  status: "building",
  stage: "generating_scenarios",
  agent: { id: AGENT_IDS.parcel, name: "Parcel helper", provider: "github" },
  createdAt: ago(48 * MINUTE),
  updatedAt: ago(2 * MINUTE),
  scenarios: [],
  evals: [],
  tools: [],
  rules: [],
  tables: [],
  agentVersions: versions("parcel", "agent", [
    {
      days: 0.034,
      by: "Demo user",
      summary: "First version from GitHub",
      ref: "main",
      commit: "e5501bc",
      level: 0.6,
    },
  ]),
  environmentVersions: [],
  suiteVersions: [],
});

export const picking = environment("picking", {
  name: "Warehouse picking desk",
  domain: "Logistics",
  type: "chat",
  description: "Tells warehouse staff which bay to visit next.",
  sourceKind: "container_image",
  image: "registry.example.com/warehouse/picking-desk:1.4",
  agent: {
    id: AGENT_IDS.picking,
    name: "Picking desk",
    provider: "container_image",
  },
  createdAt: ago(6 * DAY),
  updatedAt: ago(4 * DAY),
  scenarios: scenariosOf("picking", "pick", PICKING_SCENARIOS),
  evals: evalsOf("picking", "chat"),
  tools: [
    tool(
      "find_item",
      "Finds the bays that hold an item.",
      { item_code: "string" },
      false,
      ["stock"],
    ),
    tool(
      "reserve_item",
      "Reserves boxes for a picker.",
      { item_code: "string", quantity: "integer" },
      true,
      ["reservations"],
    ),
    tool(
      "report_short",
      "Reports a shortage or wrong label.",
      { item_code: "string", note: "string" },
      true,
      ["reports"],
    ),
  ],
  rules: ["Never reserve the same box twice.", "Glass is always picked last."],
  tables: [
    ["stock", 420, ["item_code", "bay", "count"]],
    ["reservations", 35, ["id", "item_code", "picker"]],
    ["reports", 9, ["id", "item_code", "note"]],
  ],
  prompt: "You help pickers in a warehouse. Answer with the bay first.",
  agentVersions: versions("picking", "agent", [
    { days: 6, by: "Marcus Reid", summary: "First version", level: 0.8 },
  ]),
  environmentVersions: versions("picking", "environment", [
    {
      days: 5,
      by: "Marcus Reid",
      summary: "Built from the container image",
    },
  ]),
  suiteVersions: versions("picking", "suite", [
    {
      days: 5,
      by: "Builder",
      summary: "8 scenarios from the image",
      size: 8,
      edited: [],
    },
  ]),
  runs: [
    run("picking", 1, {
      agent: 1,
      env: 1,
      suite: 1,
      ago: 4 * DAY,
      by: "Marcus Reid",
    }),
  ],
});

// What a build started in the demo ends up with: a small returns desk.
const RETURNS_SCENARIOS = STORE_SCENARIOS.slice(0, 6);
const RETURNS_TOOLS = new Set(RETURNS_SCENARIOS.flatMap((one) => one.tools));
const RETURNS_TABLES = new Set(["orders", "order_items", "refunds"]);

/** An environment whose build has only just started. */
export const newBuild = (key, { agentVersion, ...spec }) =>
  environment(key, {
    domain: "Retail support",
    type: "chat",
    description: "Answers questions about returns and refunds.",
    status: "building",
    timed: true,
    scenarios: [],
    evals: [],
    tools: [],
    rules: [],
    tables: [],
    agentVersions: [
      {
        ...version(key, "agent", 1, {
          days: 0,
          by: "Demo user",
          summary: "First version",
          level: 0.7,
          ...agentVersion,
        }),
        at: spec.createdAt,
      },
    ],
    environmentVersions: [],
    suiteVersions: [],
    ...spec,
  });

/** The build ended well: contents, first versions, ready to run. */
export const readyBuild = (env) => {
  const at = nowIso();
  const first = (piece, spec) => [
    { ...version(env.key, piece, 1, { days: 0, by: "Builder", ...spec }), at },
  ];
  Object.assign(env, {
    status: "completed",
    stage: "completed",
    updatedAt: at,
    scenarios: scenariosOf(env.key, "returns", RETURNS_SCENARIOS),
    evals: evalsOf(env.key, "chat"),
    tools: store.tools.filter((one) => RETURNS_TOOLS.has(one.name)),
    rules: store.rules.slice(0, 3),
    tables: store.tables.filter(([name]) => RETURNS_TABLES.has(name)),
    prompt: "You answer questions about returns and refunds.",
    environmentVersions: first("environment", {
      summary: env.image ? "Built from the container image" : "First build",
    }),
    suiteVersions: first("suite", {
      summary: `${RETURNS_SCENARIOS.length} scenarios from the first build`,
      size: RETURNS_SCENARIOS.length,
      edited: [],
    }),
  });
};

export const ENVIRONMENTS = [store, parcel, hotel, clinic, picking];
export const envById = (id) => ENVIRONMENTS.find((env) => env.id === id);
export const envByRunTest = (id) =>
  ENVIRONMENTS.find((env) => env.runTestId === id);
export const envOfRun = (runId) =>
  ENVIRONMENTS.find((env) =>
    [...env.runs, ...env.checkRuns].some((one) => one.id === runId),
  );
export const runById = (runId) =>
  [
    ...(envOfRun(runId)?.runs ?? []),
    ...(envOfRun(runId)?.checkRuns ?? []),
  ].find((one) => one.id === runId);
/** The version of a piece by its number; the newest without one. */
export const versionOf = (env, piece, n) => {
  const list = env[`${piece}Versions`];
  return n ? list.find((one) => one.n === n) : list.at(-1);
};
export const newestFirst = (runs) => [...runs].sort((a, b) => b.n - a.n);
