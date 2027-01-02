// ----------------------------------------------------------------------

const ROOTS = {
  AUTH: "/auth",
  DASHBOARD: "/dashboard",
};

// ----------------------------------------------------------------------

export const paths = {
  minimalUI: "https://mui.com/store/items/minimal-dashboard/",
  // OSS self-hosted first-run flow (pre-auth, no dashboard layout)
  ossSetup: "/setup",
  // AUTH
  auth: {
    jwt: {
      login: `${ROOTS.AUTH}/jwt/login`,
      register: `${ROOTS.AUTH}/jwt/register`,
      "forget-password": `${ROOTS.AUTH}/jwt/forget-password`,
      verify: `${ROOTS.AUTH}/jwt/verify`,
      sso: `${ROOTS.AUTH}/jwt/sso-sml`,
      setup_org: `${ROOTS.AUTH}/jwt/setup-org`,
      waitlist: `${ROOTS.AUTH}/jwt/waitlist`,
      org_removed: `${ROOTS.AUTH}/jwt/org-removed`,
      twoFactor: `${ROOTS.AUTH}/jwt/two-factor`,
      inviteAccepted: `${ROOTS.AUTH}/jwt/invite-accepted`,
      inviteSetPassword: (uuid, token) =>
        `${ROOTS.AUTH}/jwt/invitation/set-password/${uuid}/${token}`,
    },
  },
  // DASHBOARD
  dashboard: {
    root: ROOTS.DASHBOARD,
    models: {
      root: `${ROOTS.DASHBOARD}/models`,
      details: (id) => `${ROOTS.DASHBOARD}/models/${id}`,
    },
    settings: {
      root: `${ROOTS.DASHBOARD}/settings/profile-settings`,
      aiProviders: `${ROOTS.DASHBOARD}/settings/ai-providers`,
      manageteam: `${ROOTS.DASHBOARD}/settings/user-management`,
      integrations: `${ROOTS.DASHBOARD}/settings/integrations`,
      integrationDetail: (id) =>
        `${ROOTS.DASHBOARD}/settings/integrations/${id}`,
      workspaceIntegrations: (workspaceId) =>
        `${ROOTS.DASHBOARD}/settings/workspace/${workspaceId}/integrations`,
      workspaceIntegrationDetail: (workspaceId, id) =>
        `${ROOTS.DASHBOARD}/settings/workspace/${workspaceId}/integrations/${id}`,
      deploymentSlack: `${ROOTS.DASHBOARD}/settings/integrations/deployment-slack`,
      webhookEndpoint: (id) =>
        `${ROOTS.DASHBOARD}/settings/integrations/webhooks/${id}`,
      workspaceWebhookEndpoint: (workspaceId, id) =>
        `${ROOTS.DASHBOARD}/settings/workspace/${workspaceId}/integrations/webhooks/${id}`,
      apiKeys: `${ROOTS.DASHBOARD}/settings/api_keys`,
      keys: `${ROOTS.DASHBOARD}/settings/keys`,
      developer: `${ROOTS.DASHBOARD}/settings/developer`,
      mcpServer: `${ROOTS.DASHBOARD}/settings/mcp-server`,
      falconAIConnectors: `${ROOTS.DASHBOARD}/settings/connectors`,
      orgSettings: `${ROOTS.DASHBOARD}/settings/org-settings`,
      usageSummary: `${ROOTS.DASHBOARD}/settings/usage-summary`,
      billing: `${ROOTS.DASHBOARD}/settings/billing`,
      pricing: `${ROOTS.DASHBOARD}/settings/pricing`,
      eeLicenses: `${ROOTS.DASHBOARD}/settings/ee-licenses`,
      updates: `${ROOTS.DASHBOARD}/settings/updates`,
      deploymentHealth: `${ROOTS.DASHBOARD}/settings/deployment-health`,
    },
    performance: `${ROOTS.DASHBOARD}/performance`,
    data: `${ROOTS.DASHBOARD}/data`,
    keys: `${ROOTS.DASHBOARD}/keys`,
    tasks: `${ROOTS.DASHBOARD}/tasks`,
    users: `${ROOTS.DASHBOARD}/users`,
    evals: `${ROOTS.DASHBOARD}/evaluations`,
    metrics: {
      root: `${ROOTS.DASHBOARD}/metrics`,
      new: `${ROOTS.DASHBOARD}/metrics/new`,
      detail: (metricId) => `${ROOTS.DASHBOARD}/metrics/${metricId}`,
      edit: (metricId) => `${ROOTS.DASHBOARD}/metrics/${metricId}/edit`,
    },
    docs: `${ROOTS.DASHBOARD}/docs`,
    sync: `${ROOTS.DASHBOARD}/sync`,
    develop: `${ROOTS.DASHBOARD}/develop`,
    leaderboards: `${ROOTS.DASHBOARD}/develop/leaderboards`,
    prompt: `${ROOTS.DASHBOARD}/prompt`,
    skills: {
      root: `${ROOTS.DASHBOARD}/skills`,
      new: `${ROOTS.DASHBOARD}/skills/new`,
      detail: (id) => `${ROOTS.DASHBOARD}/skills/${id}`,
      edit: (id) => `${ROOTS.DASHBOARD}/skills/${id}/edit`,
      compare: (id) => `${ROOTS.DASHBOARD}/skills/${id}/compare`,
      contexts: `${ROOTS.DASHBOARD}/skills/contexts`,
      contextDetail: (id) => `${ROOTS.DASHBOARD}/skills/contexts/${id}`,
      contextEdit: (id) => `${ROOTS.DASHBOARD}/skills/contexts/${id}/edit`,
      contextReview: (id) => `${ROOTS.DASHBOARD}/skills/contexts/${id}/review`,
      reviews: `${ROOTS.DASHBOARD}/skills/reviews`,
      archived: `${ROOTS.DASHBOARD}/skills/archived`,
      allowance: `${ROOTS.DASHBOARD}/skills/allowance`,
      webhooks: `${ROOTS.DASHBOARD}/skills/webhooks`,
      contextRollouts: `${ROOTS.DASHBOARD}/skills/contexts/rollouts`,
      contextRollout: (id) =>
        `${ROOTS.DASHBOARD}/skills/contexts/rollouts/${id}`,
    },
    workbench: `${ROOTS.DASHBOARD}/workbench`,
    getstarted: `${ROOTS.DASHBOARD}/get-started`,
    // projects: `${ROOTS.DASHBOARD}/projects/experiment`,
    huggingface: `${ROOTS.DASHBOARD}/huggingface`,
    prototype: `${ROOTS.DASHBOARD}/prototype`,
    annotations: {
      root: `${ROOTS.DASHBOARD}/annotations`,
      labels: `${ROOTS.DASHBOARD}/annotations/labels`,
      queues: `${ROOTS.DASHBOARD}/annotations/queues`,
      queueDetail: (queueId) =>
        `${ROOTS.DASHBOARD}/annotations/queues/${queueId}`,
      annotate: (queueId) =>
        `${ROOTS.DASHBOARD}/annotations/queues/${queueId}/annotate`,
    },
    knowledge_base: `${ROOTS.DASHBOARD}/knowledge`,
    // observe: `${ROOTS.DASHBOARD}/projects/observe`,
    observe: `${ROOTS.DASHBOARD}/observe`,
    observeSessions: (projectId) =>
      `${ROOTS.DASHBOARD}/observe/${projectId}/sessions`,
    // One session's own address, at one of its turns: that of the trace
    // `traceId`. `turn`, its number, only saves looking for its page.
    observeSession: (projectId, sessionId, { traceId, turn } = {}) => {
      const at = new URLSearchParams({
        ...(traceId ? { trace: traceId } : {}),
        ...(turn ? { turn: String(turn) } : {}),
      }).toString();
      return `${ROOTS.DASHBOARD}/observe/${projectId}/session/${encodeURIComponent(sessionId)}${at ? `?${at}` : ""}`;
    },
    alerts: `${ROOTS.DASHBOARD}/alerts`,
    simulate: {
      root: `${ROOTS.DASHBOARD}/simulate`,
      agentDefinition: `${ROOTS.DASHBOARD}/simulate/agent-definitions`,
      scenarios: `${ROOTS.DASHBOARD}/simulate/scenarios`,
      simulatorAgent: `${ROOTS.DASHBOARD}/simulate/simulator-agent`,
      test: `${ROOTS.DASHBOARD}/simulate/test`,
      testCallDetails: (testId, executionId) =>
        `${ROOTS.DASHBOARD}/simulate/test/${testId}/${executionId}/call-details`,
      environments: {
        root: `${ROOTS.DASHBOARD}/simulate/environments`,
        templates: `${ROOTS.DASHBOARD}/simulate/environments/templates`,
        submissions: `${ROOTS.DASHBOARD}/simulate/environments/submissions`,
        submission: (id) =>
          `${ROOTS.DASHBOARD}/simulate/environments/submissions/${encodeURIComponent(id)}`,
        detail: (envId) => `${ROOTS.DASHBOARD}/simulate/environments/${envId}`,
        design: (draftId) =>
          `${ROOTS.DASHBOARD}/simulate/environments/design/${draftId}`,
        workspaceTab: (envId, tab) =>
          `${ROOTS.DASHBOARD}/simulate/environments/${envId}?tab=${tab}`,
        adaptation: (jobId) =>
          `${ROOTS.DASHBOARD}/simulate/environments/${jobId}?view=adaptation`,
        execution: (envId, testId, executionId) =>
          `${ROOTS.DASHBOARD}/simulate/environments/${envId}/runs/${testId}/${executionId}`,
        improvement: (envId, fixId) =>
          `${ROOTS.DASHBOARD}/simulate/environments/${envId}/improvements/${fixId}`,
        // The first run is the baseline.
        compare: (envId, runIds) =>
          `${ROOTS.DASHBOARD}/simulate/environments/${envId}/compare?runs=${runIds.map(encodeURIComponent).join(",")}`,
      },
      // Every Epoch across the workspace's environments.
      epochs: `${ROOTS.DASHBOARD}/simulate/improvements`,
      // Every RL training run across the workspace's environments.
      rlTraining: `${ROOTS.DASHBOARD}/simulate/rl-training`,
    },
    feed: `${ROOTS.DASHBOARD}/error-feed`,
    errorFeed: {
      root: `${ROOTS.DASHBOARD}/error-feed`,
      alerts: `${ROOTS.DASHBOARD}/error-feed/alerts`,
      detail: (id) => `${ROOTS.DASHBOARD}/error-feed/${id}`,
    },
    // The Insights hub (behind the insightsHub flag). Not the Observe
    // project's Insights tab, which stays at observe/:observeId/insights.
    insightsHub: {
      overview: (id) => `${ROOTS.DASHBOARD}/insights/${id}/topics`,
      root: `${ROOTS.DASHBOARD}/insights`,
      // A tab of one project, or the tab's "pick a project" page without one.
      tab: (id, t) =>
        id
          ? `${ROOTS.DASHBOARD}/insights/${id}/${t}`
          : `${ROOTS.DASHBOARD}/insights/${t}`,
      topic: (id, lens, topicId) =>
        `${ROOTS.DASHBOARD}/insights/${id}/topics/${lens}/${topicId}`,
      // A project's saved change explanations, under Reports (whyExplainer
      // flag).
      whyList: (id) => `${ROOTS.DASHBOARD}/insights/${id}/reports/why`,
      // One saved change explanation, under Reports (whyExplainer flag).
      why: (id, explanationId) =>
        `${ROOTS.DASHBOARD}/insights/${id}/reports/why/${explanationId}`,
    },
    derivedMetrics: `${ROOTS.DASHBOARD}/derived-metrics`,
    dashboards: {
      root: `${ROOTS.DASHBOARD}/dashboards`,
      detail: (id) => `${ROOTS.DASHBOARD}/dashboards/${id}`,
      widgetEditor: (dashboardId, widgetId) =>
        `${ROOTS.DASHBOARD}/dashboards/${dashboardId}/widget/${widgetId}`,
    },
    gateway: {
      root: `${ROOTS.DASHBOARD}/gateway`,
      overview: `${ROOTS.DASHBOARD}/gateway`,
      keys: `${ROOTS.DASHBOARD}/gateway/keys`,
      providers: `${ROOTS.DASHBOARD}/gateway/providers`,
      accounts: `${ROOTS.DASHBOARD}/gateway/accounts`,
      connectors: `${ROOTS.DASHBOARD}/gateway/connectors`,
      connectorDetail: (appId) => `${ROOTS.DASHBOARD}/gateway/connectors/${encodeURIComponent(appId)}`,
      integrations: `${ROOTS.DASHBOARD}/gateway/connectors`,
      models: `${ROOTS.DASHBOARD}/gateway/models`,
      playground: `${ROOTS.DASHBOARD}/gateway/playground`,
      capabilities: `${ROOTS.DASHBOARD}/gateway/capabilities`,
      guardrails: {
        root: `${ROOTS.DASHBOARD}/gateway/guardrails`,
        overview: `${ROOTS.DASHBOARD}/gateway/guardrails`,
        configuration: `${ROOTS.DASHBOARD}/gateway/guardrails/configuration`,
        policies: `${ROOTS.DASHBOARD}/gateway/guardrails/policies`,
        analytics: `${ROOTS.DASHBOARD}/gateway/guardrails/analytics`,
        feedback: `${ROOTS.DASHBOARD}/gateway/guardrails/feedback`,
        playground: `${ROOTS.DASHBOARD}/gateway/guardrails/playground`,
        logs: `${ROOTS.DASHBOARD}/gateway/guardrails/logs`,
      },
      budgets: `${ROOTS.DASHBOARD}/gateway/budgets`,
      billing: {
        root: `${ROOTS.DASHBOARD}/gateway/billing`,
        credits: `${ROOTS.DASHBOARD}/gateway/billing/credits`,
        history: `${ROOTS.DASHBOARD}/gateway/billing/history`,
        usage: `${ROOTS.DASHBOARD}/gateway/billing/usage`,
      },
      monitoring: `${ROOTS.DASHBOARD}/gateway/monitoring`,
      logs: `${ROOTS.DASHBOARD}/gateway/logs`,
      analytics: `${ROOTS.DASHBOARD}/gateway/analytics`,
      webhooks: `${ROOTS.DASHBOARD}/gateway/webhooks`,
      sessions: `${ROOTS.DASHBOARD}/gateway/sessions`,
      runs: `${ROOTS.DASHBOARD}/gateway/runs`,
      runDetail: (runId) =>
        `${ROOTS.DASHBOARD}/gateway/runs/${encodeURIComponent(runId)}`,
      customProperties: `${ROOTS.DASHBOARD}/gateway/custom-properties`,
      fallbacks: `${ROOTS.DASHBOARD}/gateway/fallbacks`,
      policies: {
        root: `${ROOTS.DASHBOARD}/gateway/policies`,
        access: `${ROOTS.DASHBOARD}/gateway/policies/access`,
        data: `${ROOTS.DASHBOARD}/gateway/policies/data`,
        presets: `${ROOTS.DASHBOARD}/gateway/policies/presets`,
        versions: `${ROOTS.DASHBOARD}/gateway/policies/versions`,
        rollout: `${ROOTS.DASHBOARD}/gateway/policies/rollout`,
      },
      mcp: `${ROOTS.DASHBOARD}/gateway/mcp`,
      experiments: `${ROOTS.DASHBOARD}/gateway/experiments`,
      settings: `${ROOTS.DASHBOARD}/gateway/settings`,
    },
    agents: `${ROOTS.DASHBOARD}/agents`,
    falconAI: `${ROOTS.DASHBOARD}/falcon-ai`,
    // Agent workspace & infrastructure routes (registered when VITE_OMEGA_CONSOLE=1).
    studio: `${ROOTS.DASHBOARD}/studio`,
    deployments: {
      root: `${ROOTS.DASHBOARD}/deployments`,
      new: `${ROOTS.DASHBOARD}/deployments/new`,
      detail: (id, tab) =>
        `${ROOTS.DASHBOARD}/deployments/${encodeURIComponent(id)}${
          tab ? `/${encodeURIComponent(tab)}` : ""
        }`,
      agents: {
        root: `${ROOTS.DASHBOARD}/deployments/agents`,
        detail: (source, id) =>
          `${ROOTS.DASHBOARD}/deployments/agents/${encodeURIComponent(
            source,
          )}/${encodeURIComponent(id)}`,
      },
    },
    sandboxes: {
      root: `${ROOTS.DASHBOARD}/sandboxes`,
      detail: (id, tab) =>
        `${ROOTS.DASHBOARD}/sandboxes/${encodeURIComponent(id)}${
          tab ? `/${encodeURIComponent(tab)}` : ""
        }`,
    },
    console: {
      root: `${ROOTS.DASHBOARD}/console`,
      // A new chat with one of the workspace's skills ready to run.
      chatWithSkill: ({ id, name }) =>
        `${ROOTS.DASHBOARD}/console/chat?platformSkill=${encodeURIComponent(id)}&skillName=${encodeURIComponent(name)}`,
    },
    omegaLanding: `${ROOTS.DASHBOARD}/home`,
    hub: {
      root: `${ROOTS.DASHBOARD}/hub`,
    },
  },
};
