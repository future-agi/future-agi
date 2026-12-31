// Invented people, workspaces and keys. No value here opens anything.
const DAY = 24 * 60 * 60 * 1000;

export const SAMPLE_WORKSPACES = [
  { id: "ws-checkout", name: "Checkout" },
  { id: "ws-support", name: "Support bot" },
  { id: "ws-sandbox", name: "Sandbox" },
];

export const SAMPLE_PEOPLE = [
  { id: "person-1", name: "Mira Sample" },
  { id: "person-2", name: "Theo Placeholder" },
  { id: "person-3", name: "Ada Example" },
];

const [checkout, support, sandbox] = SAMPLE_WORKSPACES;
const [mira, theo, ada] = SAMPLE_PEOPLE;

// name, creator, workspace, created (days ago), then what differs from an
// active personal key with full access and no expiry.
const ROWS = [
  ["Checkout production", mira, checkout, 2],
  ["Checkout staging", mira, checkout, 9, { expiresIn: 21 }],
  ["Trace dashboard", theo, checkout, 14, { scope: "observe:read" }],
  ["Nightly evaluations", theo, support, 20, { scope: "evaluations:run" }],
  ["Support bot production", ada, support, 34],
  ["Support bot load test", ada, support, 41, { enabled: false }],
  ["Mira laptop", mira, sandbox, 58, { expiresIn: -3 }],
  ["Conference demo", theo, sandbox, 75, { expiresIn: -40, enabled: false }],
  [
    "Notebook experiments with a deliberately long key name",
    ada,
    sandbox,
    90,
    { scope: "observe:read", enabled: false },
  ],
  ["Editor assistant", mira, sandbox, 96, { type: "mcp" }],
  ["Theo own key", theo, support, 110, { can_switch: false }],
  ["system_org_key", null, null, 240, { type: "system" }],
];

/** A GUID, as the API contract asks, that is plainly made up. */
export const sampleId = (n) =>
  `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;

export const sampleKeys = (now = Date.now()) =>
  ROWS.map(([key_name, creator, workspace, age, extra = {}], index) => {
    const { expiresIn, ...rest } = extra;
    const tail = String(index + 1).padStart(4, "0");
    return {
      id: sampleId(index + 1),
      key_name,
      api_key: `demo**********${tail}`,
      secret_key: `****${tail}`,
      creator,
      workspace,
      created_at: new Date(now - age * DAY).toISOString(),
      expires_at:
        expiresIn === undefined
          ? null
          : new Date(now + expiresIn * DAY).toISOString(),
      enabled: true,
      can_switch: true,
      type: "user",
      scope: "full",
      ...rest,
    };
  });
