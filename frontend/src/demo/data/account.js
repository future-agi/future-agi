/* The demo person, their organization, workspace and what they may use. */
import { CAPABILITY } from "src/hooks/useCapabilities";
import { DAY, HOUR, ago, uid } from "../ids";
import { on } from "../router";

export const ORG = {
  id: uid("org"),
  name: "maple-lane",
  display_name: "Maple Lane",
};
export const WORKSPACE = {
  id: uid("workspace"),
  name: "default",
  display_name: "Default workspace",
};
export const ME = { id: uid("user:me"), name: "Demo user" };
export const PEOPLE = {
  me: ME,
  priya: { id: uid("user:priya"), name: "Priya Shah" },
  marcus: { id: uid("user:marcus"), name: "Marcus Reid" },
};

const user = {
  id: ME.id,
  email: "demo@example.com",
  name: ME.name,
  organization_role: "Owner",
  organization: { ...ORG, ws_enabled: true },
  created_at: ago(120 * DAY),
  status: "Active",
  role: "Product",
  goals: [],
  remember_me: true,
  get_started_completed: true,
  onboarding_completed: true,
  ws_enabled: true,
  requires_org_setup: false,
  default_workspace_id: WORKSPACE.id,
  default_workspace_name: WORKSPACE.name,
  default_workspace_display_name: WORKSPACE.display_name,
  default_workspace_role: "workspace_admin",
  org_level: 15,
  ws_level: 8,
  effective_level: 15,
  has_2fa_enabled: false,
  two_factor_methods: { totp: false, passkey: false },
  org_2fa_required: false,
  restrict_simulate_to_environments: false,
  waitlist_status: null,
  profiling_step: "done",
  org_setup_pending: false,
};

// Hosted agent infrastructure is another product; the demo leaves it off.
const isOff = (id) => id.startsWith("omega");
const features = Object.fromEntries(
  Object.values(CAPABILITY).map((id) => [
    id,
    {
      display_name: id.replace(/[_.]/g, " "),
      allowed: !isOff(id),
      reason_code: isOff(id) ? "PRODUCT_NOT_ADMITTED" : null,
      requires_network: false,
      oss_baseline: false,
    },
  ]),
);
const source = { available: true, reason: null };

const members = [
  { ...PEOPLE.me, email: user.email, role: "Owner" },
  { ...PEOPLE.priya, email: "priya@example.com", role: "Admin" },
  { ...PEOPLE.marcus, email: "marcus@example.com", role: "Member" },
];

export const accountRoutes = [
  on("get /accounts/user-info/", () => user),
  on("get /accounts/get-user-profile-details/", () => ({
    name: user.name,
    email: user.email,
    org_name: ORG.name,
  })),
  on("get /api/capabilities/", () => ({
    deployment_flavor: "cloud_image",
    display_mode: "cloud",
    license_state: "not_applicable",
    run_limits: { max_executions_per_run: 1000 },
    metrics_enabled: false,
    coding_agent_attempts_enabled: true,
    voice_provider_import_enabled: true,
    features,
    experiment_run_sources: {
      workspace_id: WORKSPACE.id,
      sources: Object.fromEntries(
        ["prompt", "agent", "http", "a2a", "mcp_tool", "traces", "voice"].map(
          (kind) => [kind, source],
        ),
      ),
    },
  })),
  on("get /api/deployment-info/", () => ({
    status: true,
    result: {
      mode: "cloud",
      total_spend_budgets_enforced: false,
      budget_notices_delivered: false,
      host_update_status: false,
      sdk_urls: null,
      account_exists: true,
      public_signup_open: false,
    },
  })),
  on("get /accounts/organizations/", () => ({
    status: true,
    result: {
      organizations: [{ ...ORG, role: "Owner", level: 15, is_selected: true }],
      total_count: 1,
    },
  })),
  on("get /accounts/organizations/current/", () => ({
    status: true,
    result: { ...ORG, role: "Owner", level: 15 },
  })),
  on("get /accounts/workspace/list/", () => ({
    count: 1,
    next: null,
    previous: null,
    total_pages: 1,
    current_page: 1,
    results: [
      {
        ...WORKSPACE,
        role: "workspace_admin",
        is_default: true,
        user_ws_level: 8,
        user_ws_role: "workspace_admin",
        member_count: members.length,
        created_at: ago(120 * DAY),
        last_updated: ago(3 * HOUR),
      },
    ],
  })),
  on("post /accounts/handoff/ws-ticket/", () => ({
    status: true,
    result: { ticket: "demo-ticket", expires_in: 3600 },
  })),
  on("get /accounts/first-checks/", () => ({
    status: true,
    result: {
      keys: true,
      dataset: true,
      evaluation: true,
      experiment: true,
      observe: true,
      invite: true,
    },
  })),
  on("get /model-hub/organizations/{id}/users/", () => ({
    count: members.length,
    next: null,
    previous: null,
    total_pages: 1,
    current_page: 1,
    results: members.map(({ role, ...one }) => ({
      ...one,
      organization_role: role,
      is_active: true,
    })),
  })),
];
