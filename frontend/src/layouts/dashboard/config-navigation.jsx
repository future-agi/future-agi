import { isSurfaceShown } from "src/launch/launchSwitch";
import { useMCPStatus } from "src/sections/gateway/mcp/hooks/useMCPConfig";
import { releaseSwitchesOff } from "src/sections/gateway/mcp/hooks/useMCPReleaseFeatures";
/* eslint-disable react-refresh/only-export-components */
import React from "react";
import { useMemo } from "react";
import Box from "@mui/material/Box";
import {
  useWorkspaceFromList,
  useWorkspacesList,
} from "src/api/workspaces/list";
import { paths } from "src/routes/paths";
import { SKILLS_NAV_ICON } from "src/sections/skills/components/skillIcons";
import { agentsSidebarPath } from "src/sections/agent-playground/agentsTabs";
import { usePathname } from "src/routes/hooks";
import { HELP_LINK } from "src/config-global";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { gatewayNavIcon } from "src/sections/gateway/shell/gateway-icons";
import { useManagedModelsStatus } from "src/sections/gateway/models/hooks/useManagedModels";
import {
  isGatewayPath,
  isOmegaShellPath,
} from "src/sections/omega/shell/products";
import { useHostUpdateAccess } from "src/api/hostUpdates/host-update-status";
import { useMetricsEnabled } from "src/sections/derived-metrics/useMetricsEnabled";
import { useRestrictSimulateToEnvironments } from "src/hooks/useRestrictSimulateToEnvironments";
import {
  CAPABILITY,
  useFeatureAllowed,
  useFeatureDenied,
  useOptionalFeatureDenied,
} from "src/hooks/useCapabilities";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import {
  ROLES,
  showRoleSpecific,
  RoutesName,
} from "src/utils/rolePermissionMapping";
import {
  OMEGA_SWITCH,
  omegaConsoleSwitch,
} from "src/sections/omega/shell/flags";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import {
  agentInfrastructureOffPath,
  withAgentInfrastructure,
} from "src/sections/omega/shell/agent-infrastructure-nav";
import { ROLLOUT_STALE_MS } from "src/sections/omega/shell/rollout";
import { useOmegaProducts } from "src/sections/omega/shell/useOmegaProducts";
import {
  hasRequestable,
  useEarlyAccess,
} from "src/sections/omega/shell/useEarlyAccess";

// HO S2 (prototype-off hygiene): a door whose page reads only prototype
// paths (the DSX_PROTOTYPE entries of api/contracts/api-contract-exceptions.js)
// exists only in a prototype build. The env check is static.
const PROTOTYPE_BUILD =
  import.meta.env.VITE_ENVIRONMENT === "local" &&
  import.meta.env.VITE_PROTOTYPE_MODE === "true";
// L7b absent-sweep (nav:other-products): products outside Datasets +
// Experiments that the mocks do not serve are absent from a prototype
// build's nav (their routes redirect to /dashboard/develop). Same static gate.
const notInPrototype = (items) => (PROTOTYPE_BUILD ? [] : items);

// Design system: nav icons are Solar linear, the same set as the rest of
// the product. Names not listed fall back to the old navbar SVGs.
const EPOCH_PAGE = /\/simulate\/environments\/[^/]+\/improvements(\/|$)/;

const SOLAR_NAV_ICONS = {
  ic_blog: "solar:chart-square-linear",
  ic_analytics: "solar:database-linear",
  ic_lock: "solar:key-minimalistic-linear",
  ic_dash_tasks: "solar:checklist-minimalistic-linear",
  ic_users: "solar:users-group-rounded-linear",
  hugeicons: "solar:database-linear",
  ic_docs: "solar:document-text-linear",
  ic_booking: "solar:map-arrow-right-linear",
  ic_chat: "solar:chat-round-line-linear",
  ic_run: "solar:routing-2-linear",
  ic_prompt: "solar:notes-linear",
  ic_add_team: "solar:user-plus-linear",
  ic_help: "solar:question-circle-linear",
  ic_eval: "solar:checklist-linear",
  ic_prototype: "solar:box-linear",
  ic_annotate: "solar:pen-2-linear",
  ic_knowledge_base: "solar:book-2-linear",
  ic_alert: "solar:bell-linear",
  ic_experiment: "solar:test-tube-linear",
  ic_project: "solar:folder-linear",
  ic_sessions: "solar:layers-minimalistic-linear",
  ic_optimize: "solar:tuning-2-linear",
  ic_evaluate: "solar:clipboard-check-linear",
  ic_feed: "solar:bug-linear",
  ic_persona: "solar:user-id-linear",
  ic_agents: "solar:cpu-bolt-linear",
  ic_chartsObserve: "solar:graph-up-linear",
  ic_gateway: "solar:server-square-linear",
  ic_environment: "solar:globus-linear",
  ic_chat_nav: "solar:chat-round-line-linear",
};

const icon = (name) =>
  SOLAR_NAV_ICONS[name] ? (
    <Iconify icon={SOLAR_NAV_ICONS[name]} />
  ) : (
    <SvgColor src={`/assets/icons/navbar/${name}.svg`} />
  );

const ICONS = {
  dashboard: icon("ic_blog"),
  data: icon("ic_analytics"),
  keys: icon("ic_lock"),
  tasks: icon("ic_dash_tasks"),
  users: icon("ic_users"),
  develop: icon("hugeicons"),
  docs: icon("ic_docs"),
  journey: icon("ic_booking"),
  sync: icon("ic_chat"),
  projects: icon("ic_run"),
  prompt: icon("ic_prompt"),
  addTeam: icon("ic_add_team"),
  help: icon("ic_help"),
  getStarted: icon("ic_get_started"),
  eval: icon("ic_eval"),
  prototype: icon("ic_prototype"),
  annotate: icon("ic_annotate"),
  knowledge_base: icon("ic_knowledge_base"),
  alerts: icon("ic_alert"),
  falconAI: icon("ic_falcon_ai"),
  chat: icon("ic_chat_nav"),
  simulate: icon("ic_experiment"),
  scenarios: icon("ic_sessions"),
  simulatorAgent: icon("ic_optimize"),
  test: icon("ic_evaluate"),
  feed: icon("ic_feed"),
  agents: icon("ic_agents"),
  // The AI Gateway's mark, as the product switcher draws it.
  gateway: gatewayNavIcon("gateway"),
  // Gateway rail glyphs, so the sidebar entry and the rail item match.
  connectors: gatewayNavIcon("integrations"),
  models: gatewayNavIcon("catalog"),
  // Dashboards: a widget grid, apart from the Datasets database.
  dashboards: <Iconify icon="solar:widget-4-linear" />,
};

// Connectors and Models open the AI Gateway, whose own rail takes the place
// of this nav, so each row ends in an "In AI Gateway" line with an
// outward arrow (an icon: the self-hosted Inter subset has no arrow glyphs),
// in the secondary text colour so it reads at a glance, and says "Opens AI
// Gateway" on hover. The cue stays short so "Connectors" keeps its full
// width in the 200 px sidebar. The links' names stay "Connectors" and
// "Models".
const OPENS_AI_GATEWAY_TEXT = "Opens AI Gateway";
const AI_GATEWAY_CUE = "In AI Gateway";
export const OPENS_AI_GATEWAY = (
  <Box
    component="span"
    aria-hidden
    title={OPENS_AI_GATEWAY_TEXT}
    data-testid="opens-ai-gateway-cue"
    sx={{
      display: "inline-flex",
      alignItems: "center",
      gap: 0.25,
      typography: "caption",
      color: "text.secondary",
      whiteSpace: "nowrap",
      flexShrink: 0,
    }}
  >
    {AI_GATEWAY_CUE}
    <Iconify
      icon="solar:arrow-right-up-linear"
      width={12}
      sx={{ flexShrink: 0 }}
    />
  </Box>
);

// ----------------------------------------------------------------------

const LEGACY_SETTINGS_API_KEYS_PATH = "/dashboard/settings/api_keys";

export function useNavData() {
  // Admission controls working entries; hosted-withheld products get inert rows.
  const omegaProducts = useOmegaProducts();
  // In auto mode, only a live gateway can show the group.
  const { enabled: omegaEnabled } = useOmegaConsole();
  // Orgs created after the cutoff see only Environments in Simulate.
  const restrictSimulateToEnvironments = useRestrictSimulateToEnvironments();
  const { enabled: metricsEnabled } = useMetricsEnabled();
  const { allowed: epochsAllowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  // The Insights hub item shows only with the insightsHub flag on. Its mark
  // means a confirmed denial of both features the hub hosts (Ask needs
  // Instant eval, Reports needs Insights): never while capabilities load or
  // after a failed read, and not when one of them still works.
  const insightsHubEnabled = useInsightsHubEnabled();
  const insightsDenied = useFeatureDenied(CAPABILITY.INSIGHTS);
  const instantEvalDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const insightsHubLocked = insightsDenied && instantEvalDenied;
  const errorFeedDenied = useOptionalFeatureDenied(CAPABILITY.ERROR_FEED);
  const falconAIDenied = useOptionalFeatureDenied(CAPABILITY.FALCON_AI);

  const pathname = usePathname();
  const agentsPath = agentsSidebarPath(pathname);
  // Keep the current-page row only for an explicitly disabled deployment.
  // In auto mode a deep link must not add the group if the gateway isn't live.
  const omegaOff = !omegaEnabled && omegaConsoleSwitch() === OMEGA_SWITCH.OFF;
  const omegaOffPath = omegaOff ? agentInfrastructureOffPath(pathname) : null;
  // Other switched-off Omega pages without their own row mark Agents.
  const agentsActivePath =
    omegaOff && !omegaOffPath && isOmegaShellPath(pathname)
      ? pathname
      : paths.dashboard.agents;
  // Preserve the Build row's active state for the old underscore URL only.
  // The personal Settings keys page has its own row and active state.
  const keysActivePath =
    pathname === LEGACY_SETTINGS_API_KEYS_PATH
      ? pathname
      : paths.dashboard.keys;
  const data = useMemo(() => {
    const buildItems = [
      {
        title: "Datasets",
        path: paths.dashboard.develop,
        // Leaderboards has its own entry under the same path prefix.
        activeExcludes: [`${paths.dashboard.develop}/leaderboards`],
        icon: ICONS.develop,
        eventTrigger: () => {
          trackEvent(Events.navigationDatasetClicked, {
            [PropertyName.click]: true,
          });
        },
      },
      // A served leaderboard API does not claim its navigation surface.
      ...(isSurfaceShown("exp.leaderboards")
        ? [
            {
              title: "Leaderboards",
              path: `${paths.dashboard.develop}/leaderboards`,
              icon: <Iconify icon="solar:cup-star-linear" />,
            },
          ]
        : []),
      {
        title: "Prompts",
        path: paths.dashboard.workbench,
        icon: ICONS.prompt,
        eventTrigger: () => {
          trackEvent(Events.navigationPromptClicked, {
            [PropertyName.click]: true,
          });
        },
      },
      {
        title: "Skills",
        path: paths.dashboard.skills.root,
        icon: <Iconify icon={SKILLS_NAV_ICON} />,
      },
      {
        title: "Agents",
        path: agentsPath,
        activePath: agentsActivePath,
        icon: ICONS.agents,
        // eventTrigger: () => {
        //   trackEvent(Events.navigationPromptClicked, {
        //     [PropertyName.click]: true,
        //   });
        // },
      },
      // {
      //   title: "Prototype",
      //   path: paths.dashboard.prototype,
      //   icon: ICONS.prototype,
      //   eventTrigger: () => {
      //     trackEvent(Events.navigationPrototypeClicked, {
      //       [PropertyName.click]: true,
      //     });
      //   },
      // },
      {
        title: "Knowledge base",
        path: paths.dashboard.knowledge_base,
        icon: ICONS.knowledge_base,
        eventTrigger: () => {
          trackEvent(Events.navigationKnowledgebaseClicked, {
            [PropertyName.click]: true,
          });
        },
      },
      {
        title: "Evals",
        path: paths.dashboard.evals,
        icon: ICONS.eval,
        eventTrigger: () => {
          trackEvent(Events.navigationEvalsClicked, {
            [PropertyName.click]: true,
          });
        },
      },
    ];
    buildItems.push({
      title: "Keys",
      path: paths.dashboard.keys,
      activePath: keysActivePath,
      icon: ICONS.keys,
    });
    // The AI Gateway's model catalog, otherwise reached only through the
    // product switcher. Its name and icon match the gateway rail. Every role
    // and edition sees it, even when the catalog only lists the org's own
    // models. The gateway rail replaces this nav on gateway pages. Prototype
    // builds have no gateway pages (prototypeAbsentRoutes.js) or entry.
    buildItems.push(
      ...notInPrototype([
        // The agent connector catalog, one click from here. Settings >
        // Integrations is a different page (observability exports). The
        // page itself says when the deployment has the catalog off.
        {
          title: "Connectors",
          path: paths.dashboard.gateway.integrations,
          icon: ICONS.connectors,
          info: OPENS_AI_GATEWAY,
        },
        {
          title: "Models",
          path: paths.dashboard.gateway.models,
          icon: ICONS.models,
          info: OPENS_AI_GATEWAY,
        },
      ]),
    );
    const sections = [
      {
        subheader: "BUILD",
        items: buildItems,
      },
      {
        subheader: "OBSERVE",
        items: [
          {
            title: "Tracing",
            path: paths.dashboard.observe,
            icon: ICONS.projects,
            eventTrigger: () => {
              trackEvent(Events.navigationObserveClicked, {
                [PropertyName.click]: true,
              });
            },
          },
          {
            title: "Error Feed",
            path: paths.dashboard.errorFeed.root,
            icon: <Iconify icon="solar:bug-linear" />,
            ...(errorFeedDenied && { info: <EnterpriseMark /> }),
          },
          ...(insightsHubEnabled
            ? [
                {
                  title: "Insights",
                  path: paths.dashboard.insightsHub.root,
                  icon: <Iconify icon="solar:chart-2-linear" />,
                  ...(insightsHubLocked && { info: <EnterpriseMark /> }),
                },
              ]
            : []),
          {
            title: "Tasks",
            path: paths.dashboard.tasks,
            icon: ICONS.tasks,
          },
          {
            title: "Users",
            path: paths.dashboard.users,
            icon: ICONS.users,
          },
          {
            title: "Annotations",
            path: paths.dashboard.annotations.queues,
            icon: ICONS.annotate,
          },
          ...notInPrototype([
            {
              title: "Alerts",
              path: paths.dashboard.alerts,
              icon: ICONS.alerts,
              eventTrigger: () => {
                trackEvent(Events.navigationAlertTabClicked, {
                  [PropertyName.click]: true,
                });
              },
            },
            ...(metricsEnabled
              ? [
                  {
                    title: "Metrics",
                    path: paths.dashboard.metrics.root,
                    icon: <Iconify icon="mdi:chart-line" />,
                  },
                ]
              : []),
            {
              title: "Dashboards",
              path: paths.dashboard.dashboards.root,
              icon: ICONS.dashboards,
            },
          ]),
        ],
      },
      {
        subheader: "RL Environments",
        items: [
          {
            title: "Environment",
            path: paths.dashboard.simulate.environments.root,
            icon: <Iconify icon="solar:server-square-cloud-linear" />,
            // An Epoch's page sits under its environment's path; Epochs owns it.
            inactiveMatch: EPOCH_PAGE,
          },
          // Epochs run in environments, so an org restricted to Environments
          // sees them too; an org without Epoch does not.
          ...(epochsAllowed
            ? [
                {
                  title: "Epochs",
                  path: paths.dashboard.simulate.epochs,
                  activeMatch: EPOCH_PAGE,
                  icon: <Iconify icon="solar:magic-stick-3-linear" />,
                },
              ]
            : []),
          ...(restrictSimulateToEnvironments
              ? []
              : [
                  {
                    title: "Scenarios",
                    path: paths.dashboard.simulate.scenarios,
                    icon: ICONS.scenarios,
                    eventTrigger: () => {
                      trackEvent(Events.navigationScenariosClicked, {
                        [PropertyName.click]: true,
                      });
                    },
                  },
                  // {
                  //   title: "Simulation Agent",
                  //   path: paths.dashboard.simulate.simulatorAgent,
                  //   icon: ICONS.simulatorAgent,
                  //   eventTrigger: () => {
                  //     trackEvent(Events.navigationSimulationAgentClicked, {
                  //       [PropertyName.click]: true,
                  //     });
                  //   },
                  // },
                  {
                    title: "Run Simulation",
                    path: paths.dashboard.simulate.test,
                    icon: ICONS.test,
                    eventTrigger: () => {
                      trackEvent(Events.navigationRunTestsClicked, {
                        [PropertyName.click]: true,
                      });
                    },
                  },
                ]),
          ],
        },
      // {
      //   // subheader: "Main",
      //   items: [],
      // },
    ];

    sections.unshift({
      items: [
        {
          title: "Chat",
          path: paths.dashboard.falconAI,
          icon: ICONS.chat,
          ...(falconAIDenied && { info: <EnterpriseMark /> }),
        },
      ],
    });

    return withAgentInfrastructure(
      sections,
      omegaEnabled,
      omegaProducts.listed,
      { hostedWithheld: omegaProducts.hostedWithheld, offPath: omegaOffPath },
    );
  }, [
    agentsPath,
    agentsActivePath,
    keysActivePath,
    omegaEnabled,
    omegaOffPath,
    omegaProducts,
    restrictSimulateToEnvironments,
    metricsEnabled,
    epochsAllowed,
    insightsHubEnabled,
    insightsHubLocked,
    errorFeedDenied,
    falconAIDenied,
  ]);
  return data;
}

const DOCS_LINK = "https://docs.futureagi.com";
const OSS_HELP_LINK = "https://discord.com/invite/n2tCUKBkAw";

export function useNavUpgradeData() {
  const { user } = useAuthContext();
  const { isOSS, isLoading: deploymentModeLoading } = useDeploymentMode();
  const getStartedCompleted = user?.getStartedCompleted;
  const data = useMemo(() => {
    // OSS images ship without VITE_HELP_LINK, so point Help at the community
    // Discord unless the operator configured a support channel of their own.
    const helpLink =
      isOSS && !deploymentModeLoading ? HELP_LINK || OSS_HELP_LINK : HELP_LINK;
    const items = [
      {
        title: "Docs",
        path: DOCS_LINK,
        icon: ICONS.docs,
        eventTrigger: () => {
          trackEvent(Events.docLinkClicked, {
            [PropertyName.source]: "side_navigation",
          });
        },
      },
    ];

    if (getStartedCompleted && !PROTOTYPE_BUILD) {
      items.splice(1, 0, {
        title: "Get started",
        path: paths.dashboard.getstarted,
        icon: ICONS.getStarted,
      });
    }

    // Without a path the item renders as a link to the current route, so drop it.
    if (helpLink) {
      items.push({
        title: "Help",
        path: helpLink,
        icon: ICONS.help,
      });
    }
    return [{ subheader: "RESOURCES", items }];
  }, [getStartedCompleted, isOSS, deploymentModeLoading]);

  return data;
}

const settingsIcon = (name) => (
  <SvgColor
    src={`/assets/icons/settings/${name}.svg`}
    sx={{ width: "20px", height: "20px" }}
  />
);


export function isGatewaySettingsPath(path) {
  return (
    typeof path === "string" &&
    (path === "/dashboard/gateway" || path.startsWith("/dashboard/gateway/"))
  );
}


export function annotateGatewaySettingsItem(item) {
  if (!item || !isGatewaySettingsPath(item.path) || item.info) {
    return item;
  }
  return {
    ...item,
    info: OPENS_AI_GATEWAY,
  };
}

const SettingsIcons = {
  Summary: settingsIcon("usage_summary_new"),
  Management: settingsIcon("userManagement"),
  Keys: settingsIcon("APIKeys"),
  Providers: settingsIcon("AIProviders_new"),
  Integrations: settingsIcon("Integrations_new"),
  MCPServer: settingsIcon("MCPServer"),
  Pricing: settingsIcon("plansPricing_new"),
  Billing: settingsIcon("Billing_new"),
  Profile: settingsIcon("Profile_new"),
  Workspaces: settingsIcon("ic_new_workspace"),
  General: settingsIcon("ic_new_setting"),
  Security: settingsIcon("Security"),
};

// Billing (Settings > Billing) is open to these roles; RoleProtection on the
// route uses the same list.
const BILLING_ROLES = [ROLES.OWNER, ROLES.ADMIN, ROLES.WORKSPACE_ADMIN];

function CurrentWorkspaceMark() {
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        px: 0.5,
        py: 0.125,
        borderRadius: 0.5,
        bgcolor: "action.selected",
        color: "text.primary",
        typography: "s3",
        fontWeight: "fontWeightMedium",
        whiteSpace: "nowrap",
      }}
    >
      Current
    </Box>
  );
}

export function useNavSettingsData() {
  const { user } = useAuthContext();
  const { isCloud } = useDeploymentMode();
  const { allowed: hostUpdatesAllowed } = useHostUpdateAccess();
  const { currentWorkspaceId, currentWorkspaceRole } = useWorkspace();
  const connectorsDenied = useOptionalFeatureDenied(CAPABILITY.FALCON_AI);

  const pathname = usePathname();
  // Central billing also shows off cloud when the gateway's credit ledger
  // answers, which it never does while gateway credits are hidden
  // (sections/gateway/shell/page-status.js). Asked only where the settings
  // nav is on screen.
  const billingVisible = isCloud;
  // Falcon AI connectors exist only where the deployment allows Falcon AI;
  // while capabilities load or fail to load, the item stays off the list.
  const { allowed: falconAIAllowed } = useFeatureAllowed(CAPABILITY.FALCON_AI);

  const { data: workspaces = [] } = useWorkspacesList({
    enabled: !!user?.ws_enabled,
  });

  // Use organization role for org-level settings
  // Workspace role is only relevant for workspace-specific tabs
  const effectiveRole = user?.organization_role;
  const isOrgAdminPlus =
    effectiveRole === ROLES.OWNER || effectiveRole === ROLES.ADMIN;
  const isWsAdmin =
    isOrgAdminPlus || currentWorkspaceRole === ROLES.WORKSPACE_ADMIN;
  const wsEnabled = user?.ws_enabled;
  const { enabled: omegaEnabled } = useOmegaConsole();
  // Read only with the Omega master switch on (inside the hook).
  const { data: earlyAccess } = useEarlyAccess({ staleTime: ROLLOUT_STALE_MS });
  const showEarlyAccess = omegaEnabled && hasRequestable(earlyAccess);

  const sections = useMemo(() => {
    // Wait for user role to be loaded before rendering tabs
    // This prevents showing all tabs during initial login when role is still loading
    // Also validate that the role is a valid RBAC role to prevent stale cache issues
    const validRoles = [
      ROLES.OWNER,
      ROLES.ADMIN,
      ROLES.MEMBER,
      ROLES.VIEWER,
      ROLES.WORKSPACE_ADMIN,
      ROLES.WORKSPACE_MEMBER,
      ROLES.WORKSPACE_VIEWER,
    ];
    if (!user || !effectiveRole || !validRoles.includes(effectiveRole)) {
      return [];
    }

    // Helper to check if current role can access a route
    const canAccess = (routeName) => {
      const hasAccess = showRoleSpecific[routeName]?.[effectiveRole] ?? false;
      return hasAccess;
    };

    const result = [];

    // Section 1: Profile (all roles; Developer tab hidden per unified settings nav)
    if (canAccess(RoutesName.profile)) {
      result.push({
        items: [
          {
            title: "Profile",
            path: "/dashboard/settings/profile-settings",
            icon: SettingsIcons.Profile,
          },
        ],
      });
    }

    // Section 2: Workspace Settings (based on role permissions)
    const wsSettingsItems = [];
    // The roles that manage integrations (integrations/permissions.py): an
    // organization Owner or Admin, or an Admin of the current workspace, whose
    // organization role is Member.
    const canAccessIntegrations = isOrgAdminPlus || isWsAdmin;
    // Unified Connectors & Integrations + BYOK Providers live in AI Gateway.
    if (
      !PROTOTYPE_BUILD &&
      (canAccessIntegrations ||
        (falconAIAllowed && canAccess(RoutesName.integrations)))
    ) {
      wsSettingsItems.push({
        title: "Connectors & Integrations",
        path: paths.dashboard.gateway.connectors,
        icon: SettingsIcons.Integrations,
      });
    }
    if (canAccess(RoutesName.aiProvider)) {
      wsSettingsItems.push({
        title: "AI providers (BYOK)",
        path: paths.dashboard.gateway.providers,
        icon: SettingsIcons.Providers,
      });
    }
    // Connectors (tools for Chat) — same access as integrations
    if (canAccess(RoutesName.integrations)) {
      wsSettingsItems.push({
        title: "Connectors",
        path: "/dashboard/settings/connectors",
        icon: SettingsIcons.Integrations,
        ...(connectorsDenied && { info: <EnterpriseMark /> }),
      });
    }
    if (wsSettingsItems.length > 0) {
      result.push({
        subheader: "Workspace settings",
        items: wsSettingsItems,
      });
    }

    // Section 3: Organization (based on role permissions for each item)
    const orgItems = [];
    const realApp = !PROTOTYPE_BUILD;
    if (realApp && billingVisible && canAccess(RoutesName.usageSummary)) {
      orgItems.push({
        title: "Usage & Billing",
        path: "/dashboard/settings/usage-summary",
        icon: SettingsIcons.Summary,
      });
    }
    if (realApp && isCloud && canAccess(RoutesName.planAndPricing)) {
      orgItems.push({
        title: "Plans & pricing",
        path: "/dashboard/settings/pricing",
        icon: SettingsIcons.Pricing,
      });
    }
    if (realApp && billingVisible && canAccess(RoutesName.billing)) {
      orgItems.push({
        title: "Billing",
        path: "/dashboard/settings/billing",
        icon: SettingsIcons.Billing,
      });
    }
    if (realApp && canAccess(RoutesName.members)) {
      orgItems.push({
        title: "Members",
        path: "/dashboard/settings/user-management",
        icon: SettingsIcons.Management,
      });
    }
    // MCP Server - only for Owner/Admin
    if (realApp && isOrgAdminPlus) {
      orgItems.push({
        title: "MCP server",
        path: "/dashboard/settings/mcp-server",
        icon: SettingsIcons.MCPServer,
      });
    }
    // Org Settings - only for Owner/Admin
    if (realApp && isOrgAdminPlus) {
      orgItems.push({
        title: "Org settings",
        path: "/dashboard/settings/org-settings",
        icon: SettingsIcons.Security,
      });
    }
    if (realApp && !isCloud && isOrgAdminPlus) {
      orgItems.push({
        title: "License",
        path: "/dashboard/settings/ee-licenses",
        icon: SettingsIcons.Keys,
      });
    }
    if (realApp && hostUpdatesAllowed) {
      orgItems.push({
        title: "Updates",
        path: paths.dashboard.settings.updates,
        icon: <Iconify icon="solar:refresh-circle-linear" />,
      });
    }
    if (wsEnabled && canAccess(RoutesName.workspace)) {
      orgItems.push({
        title: "Workspaces",
        path: "/dashboard/settings/workspace",
        icon: SettingsIcons.Workspaces,
      });
    }
    // Settings → Early access: the waitlist for the hosted Omega products,
    // listed only while the server lists a product this org is not admitted
    // to (RC-01, AUDIT R1): no entry while products are internal, and none
    // for an org that already has everything it can see.
    if (showEarlyAccess) {
      orgItems.push({
        title: "Early access",
        path: "/dashboard/settings/early-access",
        icon: SettingsIcons.General,
      });
    }
    if (orgItems.length > 0) {
      result.push({
        subheader: "Organization",
        items: orgItems,
      });
    }

    // Section 4: Your Workspaces (all roles, only when workspace feature is enabled)
    if (wsEnabled) {
      result.push({
        subheader: "Your workspaces",
        items: workspaces.map((ws) => ({
          title: ws.display_name || ws.name,
          path: `/dashboard/settings/workspace/${ws.id}`,
          icon: SettingsIcons.Workspaces,
          ...(currentWorkspaceId &&
            String(ws.id) === String(currentWorkspaceId) && {
              info: <CurrentWorkspaceMark />,
            }),
        })),
      });
    }

    return result.map((section) => ({
      ...section,
      items: (section.items || []).map(annotateGatewaySettingsItem),
    }));
  }, [
    currentWorkspaceId,
    effectiveRole,
    isOrgAdminPlus,
    isWsAdmin,
    user,
    wsEnabled,
    workspaces,
    isCloud,
    showEarlyAccess,
    billingVisible,
    falconAIAllowed,
    hostUpdatesAllowed,
    connectorsDenied,
  ]);

  return sections;
}

export function useWorkspaceSettingsNav(workspaceId) {
  const { user } = useAuthContext();

  const { workspace } = useWorkspaceFromList(workspaceId);

  if (!workspaceId || !workspace) return null;

  // Check org role using the canonical user-info organization_role field.
  const userOrgRole = user?.organization_role;
  const isOrgAdminPlus =
    userOrgRole === ROLES.OWNER || userOrgRole === ROLES.ADMIN;

  // Workspace level thresholds: 8=admin, 3=member, 1=viewer (from backend Level constants)
  const wsLevel = workspace.user_ws_level ?? 0;
  const isWsAdmin = isOrgAdminPlus || wsLevel >= 8;
  const isWsViewer = !isOrgAdminPlus && wsLevel < 3;

  const items = [
    {
      title: "General",
      path: `/dashboard/settings/workspace/${workspaceId}/general`,
      icon: SettingsIcons.General,
    },
    // Workspace usage summary — commented out until workspace-level view is ready
    // {
    //   title: "Usage summary",
    //   path: `/dashboard/settings/workspace/${workspaceId}/usage`,
    //   icon: SettingsIcons.Summary,
    // },
  ];

  if (isWsAdmin) {
    items.push(
      // L7b absent-sweep: workspace Members is absent in a prototype build.
      ...(PROTOTYPE_BUILD
        ? []
        : [
            {
              title: "Members",
              path: `/dashboard/settings/workspace/${workspaceId}/members`,
              icon: SettingsIcons.Management,
            },
          ]),
      // The workspace audit log follows its launch capability, admins only.
      ...(isSurfaceShown("dataset.audit")
        ? [
            {
              title: "Audit log",
              path: `/dashboard/settings/workspace/${workspaceId}/audit-log`,
              icon: SettingsIcons.Security,
            },
          ]
        : []),
    );
  }

  if (!isWsViewer) {
    items.push(
      // L7b absent-sweep: workspace Integrations is absent in a prototype build.
      ...(PROTOTYPE_BUILD
        ? []
        : [
            {
              title: "Connectors & Integrations",
              path: paths.dashboard.gateway.connectors,
              icon: SettingsIcons.Integrations,
            },
          ]),
      {
        title: "AI providers (BYOK)",
        path: paths.dashboard.gateway.providers,
        icon: SettingsIcons.Providers,
      },
    );
  }

  return {
    name: workspace.display_name || workspace.name || "Workspace",
    data: [{ items }],
  };
}

// The AI Gateway's rail (sections/gateway/shell/gateway-rail.js): the
// sidebar shows it instead of the Future AGI nav once the AI Gateway is the
// product chosen in the switcher. The Future AGI nav links Connectors and
// Models from Build; the rest are in the rail only.
// Billing is not in the rail: it lives in Settings, the one central billing
// page, and Gateway settings links it. So the rail reads no credit ledger.
// Optional managed-model and MCP status reads filter their own offers, not
// the whole rail. Core pages remain reachable while either read is pending
// or fails; a managed offer still needs an affirmative availability response.
// Integrations is always listed (its page explains MCP off or a failed
// status); a catalog switch that is off, with no account sign-in, disables
// it with the deployment's "Not available" line.
export function useNavGatewayData() {
  return [
    {
      items: [
        {
          title: "Overview",
          path: paths.dashboard.gateway.overview,
          iconName: "solar:widget-4-linear",
        },
      ],
    },
    {
      subheader: "Configure",
      items: [
        {
          title: "Providers",
          path: paths.dashboard.gateway.providers,
          iconName: "solar:cloud-linear",
        },
        {
          title: "API Keys",
          path: paths.dashboard.gateway.keys,
          iconName: "solar:key-linear",
        },
        {
          title: "Guardrails",
          path: paths.dashboard.gateway.guardrails.root,
          iconName: "solar:shield-check-linear",
        },
        {
          title: "Fallbacks",
          path: paths.dashboard.gateway.fallbacks,
          iconName: "solar:transfer-horizontal-linear",
        },
      ],
    },
    {
      subheader: "Insights",
      items: [
        {
          title: "Request Logs",
          path: paths.dashboard.gateway.logs,
          iconName: "solar:file-search-linear",
        },
        {
          title: "Analytics",
          path: paths.dashboard.gateway.analytics,
          iconName: "solar:graph-up-linear",
        },
        {
          title: "Monitoring",
          path: paths.dashboard.gateway.monitoring,
          iconName: "solar:bell-ring-linear",
        },
        {
          title: "Sessions",
          path: paths.dashboard.gateway.sessions,
          iconName: "solar:chat-round-line-linear",
        },
        // {
        //   title: "Experiments",
        //   path: paths.dashboard.gateway.experiments,
        //   iconName: "solar:test-tube-linear",
        // },
      ],
    },
    {
      subheader: "Manage",
      items: [
        {
          title: "Budgets",
          path: paths.dashboard.gateway.budgets,
          iconName: "solar:wallet-linear",
        },
        {
          title: "Webhooks",
          path: paths.dashboard.gateway.webhooks,
          iconName: "solar:link-circle-linear",
        },
        {
          title: "Custom Properties",
          path: paths.dashboard.gateway.customProperties,
          iconName: "solar:tag-price-linear",
        },
        {
          title: "MCP Tools",
          path: paths.dashboard.gateway.mcp,
          iconName: "solar:toolbox-linear",
        },
        {
          title: "Settings",
          path: paths.dashboard.gateway.settings,
          iconName: "solar:settings-linear",
        },
      ],
    },
  ];
}

export function useNavDashBoardData() {
  const { user } = useAuthContext();
  const getStartedCompleted = user?.getStartedCompleted;
  const data = useMemo(() => {
    const arrayData = [];
    if (!getStartedCompleted) {
      arrayData.push({
        title: "Get started",
        path: paths.dashboard.getstarted,
        icon: ICONS.getStarted,
      });
    }
    return arrayData;
  }, [getStartedCompleted]);
  return [{ items: data }];
}
