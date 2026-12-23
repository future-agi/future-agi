// Which AI Gateway pages, tabs and controls are hidden, because the gateway
// and API this console ships with do not serve them.
//
// The entries below are omitted from navigation. Previously shipped tabs can
// instead remain visible with a disabled or read-only body at their renderer:
// - a hidden page is in no navigation, and its URL redirects to `redirectTo`
//   (query and hash kept);
// - a hidden tab is left out of its tab bar, and its URL opens the first tab;
// - a hidden control renders nothing, and its hooks send no request.
// An entry is deleted in the same change that makes its page, tab or control
// work, and the navigation comes back with it.
//
// The routes (routes/sections/dashboard.jsx), the gateway rail
// (gateway-rail.js), the MCP tab bar (mcp/tabs.js), Gateway settings and its
// Org config editor, the gateway credit hooks and the placeholder walk test
// all read this one module.

import { paths } from "src/routes/paths";

const gw = paths.dashboard.gateway;

export const HIDDEN_GATEWAY_PAGES = Object.freeze({
  // The capability matrix view has no backend routes registered in
  // agentcc/urls.py: the models catalog is the nearest page that works.
  capabilities: Object.freeze({ redirectTo: gw.models }),
  // Access, data, presets, versions and rollout policy views are not
  // registered in agentcc/urls.py: the guardrails page is the nearest one.
  policies: Object.freeze({ redirectTo: gw.guardrails.root }),
  // The request log keeps no run id and has no run_id filter, so a run's page
  // would list other requests as its own.
  runs: Object.freeze({ redirectTo: gw.logs }),
});

// Logs filters, by filter key (logs/hooks/useFilters.js), each with the values
// the API does apply. The request log does not keep these, and the API ignores
// a filter it does not know, so it would answer with every request. A hidden
// filter has no field in the panel, and a link that carries it opens without
// it. Only a tool call the gateway denied is stored with its category.
export const HIDDEN_LOG_FILTERS = Object.freeze({
  runId: Object.freeze([]),
  agentId: Object.freeze([]),
  step: Object.freeze([]),
  policyVariant: Object.freeze([]),
  errorClass: Object.freeze([]),
  errorCategory: Object.freeze(["denied"]),
});

// MCP tabs, by their ?tab= slug. A hidden tab is left out of the tab bar and
// its URL opens the overview tab. The MCP page is shown: the gateway connects
// the servers an organization saves (its own pool per organization), serves
// its virtual servers at /mcp/v/{id}, keeps their keys in the credential vault
// and records each tool call, and the API serves the tool-call log, the vault,
// approvals, tool revisions and the org's server registry
// (agentcc/urls_mcp_toolcalls.py, urls_mcp_credentials.py,
// urls_mcp_approvals.py, urls_mcp_revisions.py, urls_mcp_registry.py).
export const HIDDEN_MCP_TABS = Object.freeze({
  // None is hidden. Connect has its own deployment switch, client_installs in
  // the MCP status features (mcp/tabs.js shownMCPTabs). Tool revisions (trust)
  // is shown: in the default pinning mode (quarantine) the gateway holds a
  // tool of an organization's own server whose definition changed since an
  // Admin accepted it, or that the server added afterwards (unless new_tools
  // is allow), until an Admin accepts it; warn mode serves it with a warning
  // and off serves everything. Registry is shown: an Owner or Admin adds,
  // edits and removes the org's entries, and every member reads the approved
  // ones and those mirrored from the official MCP registry.
});

// Gateway settings > Org config sections, by section id. A hidden section has
// no editor tab and no summary row, and the editor never sends it, so a stored
// value is kept as it is. Open the editor's tabs by id, not by index.
// A2A and audit are visible read-only; the editor's explicit save allowlist
// still excludes both sections, independently of their navigation visibility.
export const HIDDEN_ORG_CONFIG_TABS = Object.freeze({});

// Controls hidden wherever they appear, by name, because their backing routes
// are not served by the current API.
// Credits are served by the billing API. Organization roles and explicit
// organization enablement gate new credit surfaces in useCentralBilling;
// purchase also needs billing_available. Existing cloud billing stays visible.
export const HIDDEN_GATEWAY_CONTROLS = Object.freeze({
  // PATCH /agentcc/connectors/apps/{app_id}/connection/ is not served.
  connectorConnection: true,
  // GET /agentcc/request-logs/volume/ is not served.
  requestLogVolume: true,
});

// Gateway settings tabs, by their ?tab= slug. A hidden tab is left out of the
// tab bar and its URL opens General. None is hidden: Batch jobs runs each job
// as the organization, and only an Owner or Admin can submit or cancel one.
export const HIDDEN_SETTINGS_TABS = Object.freeze({});

const has = (object, key) => Object.prototype.hasOwnProperty.call(object, key);

export function isGatewayPageHidden(pageId) {
  return has(HIDDEN_GATEWAY_PAGES, pageId);
}

export function hiddenPageRedirect(pageId) {
  return HIDDEN_GATEWAY_PAGES[pageId]?.redirectTo ?? null;
}

/** Whether Logs leaves a filter out; without a value, whether its field is. */
export function isLogFilterHidden(key, value) {
  return (
    has(HIDDEN_LOG_FILTERS, key) && !HIDDEN_LOG_FILTERS[key].includes(value)
  );
}

export function isMcpTabHidden(slug) {
  return has(HIDDEN_MCP_TABS, slug);
}

export function isOrgConfigTabHidden(sectionId) {
  return has(HIDDEN_ORG_CONFIG_TABS, sectionId);
}

export function isGatewayControlHidden(name) {
  return has(HIDDEN_GATEWAY_CONTROLS, name);
}

export function isSettingsTabHidden(slug) {
  return has(HIDDEN_SETTINGS_TABS, slug);
}
