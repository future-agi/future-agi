/* eslint-disable react-refresh/only-export-components */
import React from "react";
import { useMemo } from "react";
import Box from "@mui/material/Box";
import {
  useWorkspaceFromList,
  useWorkspacesList,
} from "src/api/workspaces/list";
import { paths } from "src/routes/paths";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { SKILLS_NAV_ICON } from "src/sections/skills/components/skillIcons";
import { agentsSidebarPath } from "src/sections/agent-playground/agentsTabs";
import { usePathname } from "src/routes/hooks";
import { HELP_LINK } from "src/config-global";
import SvgColor from "src/components/svg-color";
import { addIcon } from "@iconify/react";
import Iconify from "src/components/iconify";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAuthContext } from "src/auth/hooks";
import { isAuditLogConfigured } from "src/api/develop/dataset-access";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { useMCPStatus } from "src/sections/gateway/mcp/hooks/useMCPConfig";
import { releaseSwitchesOff } from "src/sections/gateway/mcp/hooks/useMCPReleaseFeatures";
import { gatewayNavIcon } from "src/sections/gateway/shell/gateway-icons";
import { gatewayRailGroups } from "src/sections/gateway/shell/gateway-rail";
import { useManagedModelsStatus } from "src/sections/gateway/models/hooks/useManagedModels";
import { isGatewayPath } from "src/sections/omega/shell/products";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import {
  OMEGA_SWITCH,
  omegaConsoleSwitch,
} from "src/sections/omega/shell/flags";
import {
  agentInfrastructureOffPath,
  withAgentInfrastructure,
} from "src/sections/omega/shell/agent-infrastructure-nav";
import { useOmegaProducts } from "src/sections/omega/shell/useOmegaProducts";
import { ROLLOUT_STALE_MS } from "src/sections/omega/shell/rollout";
import {
  hasRequestable,
  useEarlyAccess,
} from "src/sections/omega/shell/useEarlyAccess";
import { useMetricsEnabled } from "src/sections/derived-metrics/useMetricsEnabled";
import { useHostUpdateAccess } from "src/api/hostUpdates/host-update-status";
import { useRestrictSimulateToEnvironments } from "src/hooks/useRestrictSimulateToEnvironments";
import {
  CAPABILITY,
  useFeatureAllowed,
  useFeatureDenied,
  useOptionalFeatureDenied,
} from "src/hooks/useCapabilities";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";
import {
  ROLES,
  showRoleSpecific,
  RoutesName,
} from "src/utils/rolePermissionMapping";

// Design system: nav icons are Solar linear, the same set as the rest of
// the product. Names not listed fall back to the old navbar SVGs.
// An Epoch's own page: /simulate/environments/<env>/improvements/<epoch>.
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
};

// ----------------------------------------------------------------------

export function useNavData() {
  const { currentWorkspaceId, currentWorkspaceRole } = useWorkspace();
  const omegaProducts = useOmegaProducts({ workspaceId: currentWorkspaceId });
  const { enabled: omegaEnabled } = useOmegaConsole();
  const pathname = usePathname();
  const omegaOff = !omegaEnabled && omegaConsoleSwitch() === OMEGA_SWITCH.OFF;
  const omegaOffPath = omegaOff ? agentInfrastructureOffPath(pathname) : null;
  const { user } = useAuthContext();
  const userOrgRole = user?.organization_role;
  const userDefaultWsRole = user?.default_workspace_role;
  const isOwner = userOrgRole === "Owner";
  const effectiveWsRole = currentWorkspaceRole || userDefaultWsRole;
  const isAdmin =
    userOrgRole === "Admin" || effectiveWsRole === "workspace_admin";
  // Orgs created after the cutoff see only Environments in Simulate.
  const restrictSimulateToEnvironments = useRestrictSimulateToEnvironments();
  const agentsPath = agentsSidebarPath(pathname);
  const { enabled: metricsEnabled } = useMetricsEnabled();
  // Fails closed: hidden while capabilities load, as Metrics is.
  const { allowed: epochsAllowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  // The Insights hub item shows only with the insightsHub flag on. Its mark
  // means a confirmed denial of both features the hub hosts (Ask needs
  // Instant eval, Reports needs Insights): never while capabilities load or
  // after a failed read, and not when one of them still works.
  const insightsHubEnabled = useInsightsHubEnabled();
  // Its hover text names the hub's tabs, so Topics only with its flag on.
  const topicsTabEnabled = useTopicsTabEnabled();
  const insightsDenied = useFeatureDenied(CAPABILITY.INSIGHTS);
  const instantEvalDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const insightsHubLocked = insightsDenied && instantEvalDenied;
  const errorFeedDenied = useOptionalFeatureDenied(CAPABILITY.ERROR_FEED);
  const falconAIDenied = useOptionalFeatureDenied(CAPABILITY.FALCON_AI);
  const data = useMemo(() => {
    const buildItems = [
      {
        title: "Dataset",
        path: paths.dashboard.develop,
        activeExcludes: [paths.dashboard.leaderboards],
        icon: ICONS.develop,
        eventTrigger: () => {
          trackEvent(Events.navigationDatasetClicked, {
            [PropertyName.click]: true,
          });
        },
      },
      ...(isSurfaceShown("exp.leaderboards")
        ? [
            {
              title: "Leaderboards",
              path: paths.dashboard.leaderboards,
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
        activePath: paths.dashboard.agents,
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
    if (isOwner || isAdmin) {
      buildItems.push({
        title: "Keys",
        path: paths.dashboard.keys,
        icon: ICONS.keys,
      });
    }
    // The AI Gateway's connector and model catalogs, otherwise reached through
    // the product switcher. Their names and icons match the gateway rail.
    buildItems.push(
      {
        title: "Connectors",
        path: paths.dashboard.gateway.integrations,
        icon: ICONS.connectors,
        ...OPENS_AI_GATEWAY_INFO,
      },
      {
        title: "Models",
        path: paths.dashboard.gateway.models,
        icon: ICONS.models,
        ...OPENS_AI_GATEWAY_INFO,
      },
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
                  tooltip: topicsTabEnabled
                    ? "Topics, Ask and Insights tabs for every project"
                    : "Ask and Insights tabs for every project",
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
            icon: ICONS.data,
          },
        ],
      },
      {
        subheader: "Environments",
        items: [
          {
            title: "Environments",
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
          // Same gate as Environment: RL trains on environments.
          {
            title: "RL training",
            path: paths.dashboard.simulate.rlTraining,
            icon: <Iconify icon="solar:tuning-2-linear" />,
          },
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
      {
        hostedWithheld: omegaProducts.hostedWithheld,
        offPath: omegaOffPath,
        needsSetup: omegaProducts.needsSetup,
      },
    );
  }, [
    isOwner,
    isAdmin,
    agentsPath,
    restrictSimulateToEnvironments,
    metricsEnabled,
    epochsAllowed,
    insightsHubEnabled,
    insightsHubLocked,
    topicsTabEnabled,
    errorFeedDenied,
    falconAIDenied,
    omegaEnabled,
    omegaOffPath,
    omegaProducts.listed,
    omegaProducts.hostedWithheld,
    omegaProducts.needsSetup,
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

    if (getStartedCompleted) {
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
    sx={{ width: "18px", height: "18px" }}
  />
);

addIcon("solar:arrow-right-up-linear", {
  body: '<path fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M6 18L18 6m0 0H9m9 0v9"/>',
  width: 24,
  height: 24,
});

export const OPENS_AI_GATEWAY_TEXT = "Opens AI Gateway";
export const AI_GATEWAY_CUE = "In AI Gateway";

// Settings paths whose route redirects into AI Gateway (routes/sections/
// dashboard.jsx: LegacyConnectorsRedirect sends both to Gateway Connectors).
// An item linking to one of them lands in AI Gateway, so it carries the cue
// as a direct /dashboard/gateway link does.
export const SETTINGS_PATHS_OPENING_AI_GATEWAY = [
  "/dashboard/settings/connectors",
  "/dashboard/settings/falcon-ai-connectors",
];

export function isGatewaySettingsPath(path) {
  if (typeof path !== "string") return false;
  const pathname = path.split(/[?#]/)[0].replace(/\/+$/, "");
  return (
    pathname === "/dashboard/gateway" ||
    pathname.startsWith("/dashboard/gateway/") ||
    SETTINGS_PATHS_OPENING_AI_GATEWAY.includes(pathname)
  );
}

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
      width={11}
      sx={{ flexShrink: 0 }}
    />
  </Box>
);

// The visible cue is decorative (aria-hidden) so the link keeps its title as
// its name; `infoDescription` gives the link the accessible description
// "Opens AI Gateway" (nav-section/vertical/nav-item.jsx).
export const OPENS_AI_GATEWAY_INFO = {
  info: OPENS_AI_GATEWAY,
  infoDescription: OPENS_AI_GATEWAY_TEXT,
};

// Every Settings item that leads into AI Gateway carries the cue, whatever
// other mark it had: where the user lands matters more.
export function annotateGatewaySettingsItem(item) {
  if (!item || !isGatewaySettingsPath(item.path)) {
    return item;
  }
  return {
    ...item,
    ...OPENS_AI_GATEWAY_INFO,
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
      ROLES.OPERATOR,
      ROLES.VIEWER,
      ROLES.WORKSPACE_ADMIN,
      ROLES.WORKSPACE_MEMBER,
      ROLES.WORKSPACE_OPERATOR,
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

    // Section 1: Profile and Developer (all roles)
    if (canAccess(RoutesName.profile)) {
      result.push({
        items: [
          {
            title: "Profile",
            path: "/dashboard/settings/profile-settings",
            icon: SettingsIcons.Profile,
          },
          {
            title: "Developer",
            path: paths.dashboard.settings.developer,
            icon: <Iconify icon="solar:code-linear" width={18} />,
          },
        ],
      });
    }

    // Section 2: Workspace Settings (based on role permissions)
    const wsSettingsItems = [];
    const canAccessIntegrations = isOrgAdminPlus || isWsAdmin;
    if (canAccess(RoutesName.integrations) && canAccessIntegrations) {
      wsSettingsItems.push({
        title: "Integrations",
        path: "/dashboard/settings/integrations",
        icon: SettingsIcons.Integrations,
      });
    }
    if (canAccess(RoutesName.aiProvider)) {
      wsSettingsItems.push({
        title: "AI Providers",
        path: "/dashboard/settings/ai-providers",
        icon: SettingsIcons.Providers,
      });
    }
    // Connectors: the route redirects to AI Gateway Connectors, so
    // annotateGatewaySettingsItem gives this item the "In AI Gateway" cue.
    if (canAccess(RoutesName.integrations)) {
      wsSettingsItems.push({
        title: "Connectors",
        path: "/dashboard/settings/connectors",
        icon: SettingsIcons.Integrations,
      });
    }
    if (wsSettingsItems.length > 0) {
      result.push({
        subheader: "Workspace Settings",
        items: wsSettingsItems,
      });
    }

    // Section 3: Organization (based on role permissions for each item)
    const orgItems = [];
    if (isCloud && canAccess(RoutesName.usageSummary)) {
      orgItems.push({
        title: "Usage & Billing",
        path: "/dashboard/settings/usage-summary",
        icon: SettingsIcons.Summary,
      });
    }
    if (isCloud && canAccess(RoutesName.planAndPricing)) {
      orgItems.push({
        title: "Plans & Pricing",
        path: "/dashboard/settings/pricing",
        icon: SettingsIcons.Pricing,
      });
    }
    if (isCloud && canAccess(RoutesName.billing)) {
      orgItems.push({
        title: "Billing",
        path: "/dashboard/settings/billing",
        icon: SettingsIcons.Billing,
      });
    }
    if (canAccess(RoutesName.members)) {
      orgItems.push({
        title: "Members",
        path: "/dashboard/settings/user-management",
        icon: SettingsIcons.Management,
      });
    }
    // MCP Server - only for Owner/Admin
    if (isOrgAdminPlus) {
      orgItems.push({
        title: "MCP Server",
        path: "/dashboard/settings/mcp-server",
        icon: SettingsIcons.MCPServer,
      });
    }
    // Org Settings - only for Owner/Admin
    if (isOrgAdminPlus) {
      orgItems.push({
        title: "Org Settings",
        path: "/dashboard/settings/org-settings",
        icon: SettingsIcons.Security,
      });
      orgItems.push({
        title: "Audit Log",
        path: "/dashboard/settings/audit-log",
        icon: <Iconify icon="solar:history-linear" />,
      });
      orgItems.push({
        title: "Deployment health",
        path: paths.dashboard.settings.deploymentHealth,
        icon: <Iconify icon="solar:heart-pulse-linear" />,
      });
    }
    if (!isCloud && isOrgAdminPlus) {
      orgItems.push({
        title: "License",
        path: "/dashboard/settings/ee-licenses",
        icon: SettingsIcons.Keys,
      });
    }
    if (hostUpdatesAllowed) {
      orgItems.push({
        title: "Updates",
        path: paths.dashboard.settings.updates,
        icon: <Iconify icon="mdi:update" />,
      });
    }
    if (wsEnabled && canAccess(RoutesName.workspace)) {
      orgItems.push({
        title: "Workspaces",
        path: "/dashboard/settings/workspace",
        icon: SettingsIcons.Workspaces,
      });
    }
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
        subheader: "Your Workspaces",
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
    hostUpdatesAllowed,
    showEarlyAccess,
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
    //   title: "Usage Summary",
    //   path: `/dashboard/settings/workspace/${workspaceId}/usage`,
    //   icon: SettingsIcons.Summary,
    // },
  ];

  if (isWsAdmin) {
    items.push({
      title: "Members",
      path: `/dashboard/settings/workspace/${workspaceId}/members`,
      icon: SettingsIcons.Management,
    });
    if (isAuditLogConfigured()) {
      items.push({
        title: "Audit Log",
        path: `/dashboard/settings/workspace/${workspaceId}/audit-log`,
        icon: <Iconify icon="solar:history-linear" />,
      });
    }
  }

  if (!isWsViewer) {
    items.push(
      {
        title: "Integrations",
        path: `/dashboard/settings/workspace/${workspaceId}/integrations`,
        icon: SettingsIcons.Integrations,
      },
      {
        title: "AI Providers",
        path: `/dashboard/settings/workspace/${workspaceId}/ai-providers`,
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
// Optional managed-model and MCP status reads filter their own offers, not
// the whole rail. Core pages remain reachable while either read is pending
// or fails; a managed offer still needs an affirmative availability response.
export function useNavGatewayData() {
  const pathname = usePathname();
  const status = useManagedModelsStatus({ enabled: isGatewayPath(pathname) });
  const mcp = useMCPStatus(isGatewayPath(pathname) ? "default" : null);
  const integrationsOff =
    releaseSwitchesOff(mcp).catalog &&
    mcp.data?.features?.upstream_oauth !== true;
  const integrations = !integrationsOff;
  const noManagedModels = status.data?.available !== true;
  return useMemo(
    () => gatewayRailGroups({ noManagedModels, integrations, integrationsOff }),
    [noManagedModels, integrations, integrationsOff],
  );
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
