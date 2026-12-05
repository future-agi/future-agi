/* eslint-disable react-refresh/only-export-components */
import React from "react";
import { useMemo } from "react";
import {
  useWorkspaceFromList,
  useWorkspacesList,
} from "src/api/workspaces/list";
import { paths } from "src/routes/paths";
import { HELP_LINK } from "src/config-global";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
/* Agent improvement sits behind an internal workspace flag (RSI PRD rollout). */
import { useAgentImprovementFlag } from "src/sections/simulate-v2/_mock/featureFlags";
import { useRunningNow } from "src/sections/simulate-v2/_mock/runningNow";
import {
  ROLES,
  showRoleSpecific,
  RoutesName,
} from "src/utils/rolePermissionMapping";

// Design system: nav icons are Solar linear, the same set as the rest of
// the product. Names not listed fall back to the old navbar SVGs.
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
  ic_skills: "solar:lightbulb-bolt-linear",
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
  skills: icon("ic_skills"),
  alerts: icon("ic_alert"),
  falconAI: icon("ic_falcon_ai"),
  chat: icon("ic_chat_nav"),
  simulate: icon("ic_experiment"),
  agentDefinition: icon("ic_project"),
  scenarios: icon("ic_sessions"),
  simulatorAgent: icon("ic_optimize"),
  test: icon("ic_evaluate"),
  feed: icon("ic_feed"),
  persona: icon("ic_persona"),
  agents: icon("ic_agents"),
  improvements: icon("ic_chartsObserve"),
  rlTraining: icon("ic_optimize"),
};

// ----------------------------------------------------------------------

export function useNavData() {
  const { user } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const userOrgRole = user?.organization_role;
  const userDefaultWsRole = user?.default_workspace_role;
  const isOwner = userOrgRole === "Owner";
  const effectiveWsRole = currentWorkspaceRole || userDefaultWsRole;
  const isAdmin =
    userOrgRole === "Admin" || effectiveWsRole === "workspace_admin";
  const improving = useAgentImprovementFlag();
  /* Runs going right now — a count beside Environments, nothing more. */
  const runningNow = useRunningNow();
  const data = useMemo(() => {
    const buildItems = [
      {
        title: "Dataset",
        path: paths.dashboard.develop,
        icon: ICONS.develop,
        eventTrigger: () => {
          trackEvent(Events.navigationDatasetClicked, {
            [PropertyName.click]: true,
          });
        },
      },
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
        title: "Agents",
        path: paths.dashboard.agents,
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
      /* Skills library (clarified plan): reusable skills, versioned, tested and promoted. */
      {
        title: "Skills",
        path: paths.dashboard.simulate.skills,
        icon: ICONS.skills,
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
          },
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
          {
            title: "Dashboards",
            path: paths.dashboard.dashboards.root,
            icon: ICONS.data,
          },
        ],
      },
      {
        subheader: "GATEWAY",
        items: [
          {
            title: "Gateway",
            path: paths.dashboard.gateway.root,
            icon: <Iconify icon="solar:routing-2-linear" />,
            hasChildren: true,
          },
        ],
      },
      {
        subheader: "Simulate",
        items: [
          // ── Revamped simulation flow (prototype) ──
          // Environment-first entry point. The legacy Agent Definition /
          // Scenarios / Personas items are commented out rather than deleted:
          // their routes still work by URL so the old screens can be compared
          // against the new flow during review.
          {
            title: "Environments",
            path: paths.dashboard.simulate.environments,
            icon: ICONS.simulatorAgent,
            ...(runningNow > 0 && {
              info: (
                <span
                  title={`${runningNow} running now — runs, improvements and builds`}
                  style={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {runningNow}
                </span>
              ),
            }),
          },
          /* Improvements — workspace-wide runs surface. Each row is
             one source (an env or a dataset); clicking drills into
             that source's runs summary. Hidden when the workspace's
             internal agentImprovement flag is off. */
          ...(improving
            ? [
                {
                  title: "Epochs",
                  path: paths.dashboard.simulate.improvements,
                  icon: ICONS.improvements,
                },
              ]
            : []),
          {
            title: "RL training",
            path: paths.dashboard.simulate.rlTraining,
            icon: ICONS.rlTraining,
          },
          // {
          //   title: "Agent Definition",
          //   path: paths.dashboard.simulate.agentDefinition,
          //   icon: ICONS.agentDefinition,
          //   eventTrigger: () => {
          //     trackEvent(Events.navigationAlertDefinitionClicked, {
          //       [PropertyName.click]: true,
          //     });
          //   },
          // },
          // {
          //   title: "Scenarios",
          //   path: paths.dashboard.simulate.scenarios,
          //   icon: ICONS.scenarios,
          //   eventTrigger: () => {
          //     trackEvent(Events.navigationScenariosClicked, {
          //       [PropertyName.click]: true,
          //     });
          //   },
          // },
          // {
          //   title: "Personas",
          //   path: paths.dashboard.simulate.personas,
          //   icon: ICONS.persona,
          //   eventTrigger: () => {
          //     trackEvent(Events.navigationPersonasClicked, {
          //       [PropertyName.click]: true,
          //     });
          //   },
          // },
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
          /* Simulated Runs used to have its own sidebar entry; the
             created-environments list moved to the My Environments tab
             on /environments, so the standalone nav item is no longer
             needed. The /simulate/test route stays reachable for
             direct-URL access — nothing was deleted, only the nav
             entry. */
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
        },
      ],
    });

    return sections;
  }, [isOwner, isAdmin, improving, runningNow]);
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
    sx={{ width: "20px", height: "20px" }}
  />
);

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

export function useNavSettingsData() {
  const { user } = useAuthContext();
  const { isCloud } = useDeploymentMode();
  const { currentWorkspaceRole } = useWorkspace();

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

    // Section 1: Profile (all roles)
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
            path: "/dashboard/settings/developer",
            icon: <Iconify icon="solar:code-linear" width={20} />,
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
    // Falcon AI Connectors — same access as integrations
    if (canAccess(RoutesName.integrations)) {
      wsSettingsItems.push({
        title: "Falcon AI Connectors",
        path: "/dashboard/settings/falcon-ai-connectors",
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
        title: "Usage Summary",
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
    }
    if (!isCloud && isOrgAdminPlus) {
      orgItems.push({
        title: "License",
        path: "/dashboard/settings/ee-licenses",
        icon: SettingsIcons.Keys,
      });
    }
    if (wsEnabled && canAccess(RoutesName.workspace)) {
      orgItems.push({
        title: "Workspaces",
        path: "/dashboard/settings/workspace",
        icon: SettingsIcons.Workspaces,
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
        })),
      });
    }

    return result;
  }, [
    effectiveRole,
    isOrgAdminPlus,
    isWsAdmin,
    user,
    wsEnabled,
    workspaces,
    isCloud,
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
