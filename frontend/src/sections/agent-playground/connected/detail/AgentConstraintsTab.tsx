import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Chip,
  InputBase,
  Link,
  MenuItem,
  Select,
  Stack,
  Switch,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import type { SelectChangeEvent } from "@mui/material";
import {
  useAgentVersionValues,
  useCodeTree,
  useStoredAgent,
  useUpdateAgentConstraints,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  formatCredits,
  formatMinutes,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";
import {
  CONSTRAINT_BUDGET_STEPS,
  CONSTRAINT_MINUTE_STEPS,
  constraintsReadOnlyReason,
  detectedProvidersFor,
  extractCatalogModelsByProvider,
  isCodeAgentForConstraints,
  isCustomConstraints,
  modelKey,
  modelOptionsFor,
  normalizeConstraints,
  plural,
  stepsWithCurrent,
  suggestedModelsForProviders,
  surfacesForAgent,
  unavailableSurfaceReasons,
  unknownModelWarningFor,
  type AgentEpochConstraints,
  type AgentEpochConstraintsPatch,
  type AgentMustPassSummary,
  type EpochModelMode,
  type EpochSurfaceId,
} from "./agentConstraints";
import ProtectedFilesPicker from "./ProtectedFilesPicker";
import { MONO } from "./format";
import useAgentRoute from "./useAgentRoute";

const SUITE_SIZED = "";
const MUST_PASS_COLLAPSED = 4;
const ORG_CATALOG_PAGE_LIMIT = 200;
const ORG_CATALOG_MAX_PAGES = 5;

const selectSx = {
  height: 30,
  minWidth: 168,
  typography: "s2",
  "& .MuiSelect-select": { typography: "s2", py: 0.5 },
};

const segmentedToggleSx = {
  p: "2px",
  borderRadius: "6px",
  bgcolor: "background.neutral",
  border: "1px solid",
  borderColor: "divider",
  "& .MuiToggleButton-root": {
    border: 0,
    borderRadius: "4px !important",
    px: 1.25,
    py: 0.25,
    height: 26,
    typography: "s2",
    fontWeight: 500,
    textTransform: "none",
    color: "text.secondary",
    "&.Mui-selected": {
      bgcolor: "background.paper",
      color: "text.primary",
      "&:hover": { bgcolor: "background.paper" },
    },
  },
};

function HintIcon({ text }: { text?: string }) {
  if (!text) return null;
  return (
    <CustomTooltip title={text} show type="dark" arrow size="small">
      <Box
        component="span"
        aria-label={text}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          color: "text.tertiary",
          cursor: "default",
          flexShrink: 0,
        }}
      >
        <Iconify icon="solar:info-circle-linear" width={14} />
      </Box>
    </CustomTooltip>
  );
}

function Section({
  title,
  subtitle,
  children,
}: {
  title: string;
  subtitle: string;
  children: ReactNode;
}) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", md: "240px minmax(0, 1fr)" },
        gap: { xs: 1.5, md: 3 },
        py: 2.5,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: 0, pt: 0 },
      }}
    >
      <Box>
        <Typography sx={{ typography: "m3", fontWeight: 500 }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}>
          {subtitle}
        </Typography>
      </Box>
      <Box sx={{ minWidth: 0 }}>{children}</Box>
    </Box>
  );
}

function FlatCard({ children }: { children: ReactNode }) {
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {children}
    </Box>
  );
}

function SettingRow({
  title,
  body,
  hint,
  first = false,
  children,
}: {
  title: string;
  body?: string;
  hint?: string;
  first?: boolean;
  children?: ReactNode;
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        px: 2,
        py: 1.25,
        borderTop: first ? "none" : "1px solid",
        borderColor: "divider",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {title}
        </Typography>
        {body && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ mt: 0.25 }}
          >
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {body}
            </Typography>
            <HintIcon text={hint} />
          </Stack>
        )}
      </Box>
      {children}
    </Stack>
  );
}

function OutLine({
  icon,
  labels,
  why,
  hint,
}: {
  icon: string;
  labels: string[];
  why: string;
  hint?: string;
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{ minWidth: 0 }}
    >
      <Iconify
        icon={icon}
        width={14}
        sx={{ color: "text.disabled", flexShrink: 0 }}
      />
      <Typography
        sx={{ typography: "s3", color: "text.secondary", minWidth: 0 }}
      >
        <Box component="span" sx={{ color: "text.primary", fontWeight: 500 }}>
          {labels.join(", ")}
        </Box>
        {` · ${why}`}
      </Typography>
      <HintIcon text={hint} />
    </Stack>
  );
}

function MustPassSection({
  summary,
}: {
  summary: AgentMustPassSummary | null | undefined;
}) {
  const [showAll, setShowAll] = useState(false);
  const total = summary?.total ?? 0;
  const environments = summary?.environments ?? [];
  const envsWithMustPass = environments.filter((env) => env.count > 0);
  const visible = showAll
    ? environments
    : environments.slice(0, MUST_PASS_COLLAPSED);

  return (
    <>
      <SettingRow
        title="Must-pass scenarios"
        body={
          total > 0
            ? `${total} across ${plural(envsWithMustPass.length || environments.length, "environment")} — any that breaks disqualifies`
            : "None marked yet"
        }
        hint="Mark them on each environment's Scenarios tab."
      >
        <Typography
          data-testid="constraints-must-pass-total"
          sx={{
            typography: "s2",
            fontWeight: 600,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {total}
        </Typography>
      </SettingRow>

      {environments.length > 0 && (
        <Box sx={{ px: 2, pb: 1.25 }}>
          {visible.map((env) => (
            <Stack
              key={env.id}
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ py: 0.375, minWidth: 0 }}
            >
              <Iconify
                icon="solar:shield-check-linear"
                width={14}
                sx={{ color: "text.tertiary", flexShrink: 0 }}
              />
              <Link
                component={RouterLink}
                href={paths.dashboard.simulate.environments.workspaceTab(
                  env.id,
                  "scenarios",
                )}
                underline="hover"
                sx={{
                  typography: "s3",
                  color: "text.primary",
                  flex: 1,
                  minWidth: 0,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {env.name}
              </Link>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  flexShrink: 0,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {env.count > 0
                  ? `${plural(env.count, "must-pass scenario")}`
                  : "None marked"}
              </Typography>
            </Stack>
          ))}
          {environments.length > MUST_PASS_COLLAPSED && (
            <Link
              component="button"
              type="button"
              underline="hover"
              onClick={() => setShowAll((prev) => !prev)}
              sx={{ typography: "s3", fontWeight: 500, mt: 0.5 }}
            >
              {showAll ? "Show fewer" : `Show all ${environments.length}`}
            </Link>
          )}
        </Box>
      )}
    </>
  );
}

/**
 * Agent Constraints tab: what an Epoch may change on this agent, protected
 * files, model switching guardrails, must-pass scenarios, and default budget.
 * Every edit auto-saves via PUT /agent-definitions/{id}/edit/.
 */
export default function AgentConstraintsTab() {
  const { agentId, agent, query, versionId } = useAgentRoute();
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext() as { role?: string };
  const { currentOrganizationId } = useOrganization() as {
    currentOrganizationId?: string | null;
  };
  const { currentWorkspaceId } = useWorkspace() as {
    currentWorkspaceId?: string | null;
  };
  const canEdit = Boolean(
    role && RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role],
  );
  const updateConstraints = useUpdateAgentConstraints(agentId);
  const [customModel, setCustomModel] = useState("");
  const [debouncedCustomModel, setDebouncedCustomModel] = useState("");
  const [typedModelsByAgent, setTypedModelsByAgent] = useState<
    Record<string, string[]>
  >({});

  useEffect(() => {
    if (!customModel.trim()) {
      setDebouncedCustomModel("");
      return undefined;
    }
    const timer = setTimeout(() => setDebouncedCustomModel(customModel), 300);
    return () => clearTimeout(timer);
  }, [customModel]);
  const typedModels = typedModelsByAgent[agentId] ?? [];

  const isCodeAgent = isCodeAgentForConstraints(agent);
  // The edit route refuses an agent an environment manages (409
  // managed_by_environment), so its constraints change from there.
  const managed = Boolean(agent?.managedByEnvironment);
  const readOnlyReason = managed
    ? "An environment manages this agent; change it from there."
    : constraintsReadOnlyReason(agent);
  const controlsDisabled = !canEdit || !isCodeAgent || managed;

  const codeTreeQuery = useCodeTree(agentId, versionId, {
    enabled: !!agent && isCodeAgent && !!versionId,
  });

  const wantProviderModels =
    !!agent &&
    isCodeAgent &&
    !!versionId &&
    normalizeConstraints(agent.epochConstraints).model.mode === "approved";

  const versionValuesQuery = useAgentVersionValues(
    wantProviderModels ? agentId : null,
    wantProviderModels ? versionId : null,
  );
  const storedAgentQuery = useStoredAgent(agentId, versionId, {
    enabled: wantProviderModels,
  });
  const modelListUrl = (
    endpoints as { develop?: { modelList?: string } } | undefined
  )?.develop?.modelList;
  const orgModelCatalogQuery = useQuery({
    queryKey: [
      "agent-constraints-model-catalog",
      currentOrganizationId ?? null,
      currentWorkspaceId ?? null,
    ],
    queryFn: async ({ signal }) => {
      const firstRes = await axios.get(modelListUrl!, {
        params: { model_type: "llm", limit: ORG_CATALOG_PAGE_LIMIT },
        signal,
      });
      const firstData = firstRes.data;
      if (!firstData || !Array.isArray(firstData.results)) {
        return firstData;
      }
      const results: unknown[] = [...firstData.results];
      let next = firstData.next;
      let page = 1;
      while (
        next &&
        page < ORG_CATALOG_MAX_PAGES &&
        !results.some((row) =>
          Boolean(
            row &&
              typeof row === "object" &&
              (row as Record<string, unknown>).is_available === false,
          ),
        )
      ) {
        page += 1;
        const nextRes = await axios.get(modelListUrl!, {
          params: { model_type: "llm", limit: ORG_CATALOG_PAGE_LIMIT, page },
          signal,
        });
        const pageRows = nextRes.data?.results;
        if (!Array.isArray(pageRows) || pageRows.length === 0) break;
        results.push(...pageRows);
        next = nextRes.data?.next;
      }
      return { results };
    },
    enabled: wantProviderModels && Boolean(modelListUrl),
    staleTime: 30 * 60 * 1000,
    retry: false,
  });
  const catalogByProvider = useMemo(
    () => extractCatalogModelsByProvider(orgModelCatalogQuery.data),
    [orgModelCatalogQuery.data],
  );

  const detectedProviders = useMemo(() => {
    const values = versionValuesQuery.data;
    const envNames: string[] = [];
    if (values) {
      for (const entry of values.names ?? []) {
        if (entry?.name) envNames.push(entry.name);
      }
      for (const name of values.missingRequired ?? []) {
        if (name) envNames.push(name);
      }
      for (const group of values.requiredChoices ?? []) {
        if (Array.isArray(group)) {
          for (const name of group) {
            if (name) envNames.push(name);
          }
        }
      }
    }
    const storedModel = storedAgentQuery.data?.agent?.model;
    return detectedProvidersFor({
      provider: agent?.provider,
      model: agent?.model,
      envNames,
      storedModelProvider: storedModel?.provider,
      storedModelName: storedModel?.name,
    });
  }, [
    agent?.provider,
    agent?.model,
    versionValuesQuery.data,
    storedAgentQuery.data,
  ]);

  const codeFiles = useMemo<string[]>(() => {
    const raw = codeTreeQuery.data?.files;
    if (!Array.isArray(raw)) return [];
    return raw
      .map((entry: { path?: string } | string) =>
        typeof entry === "string" ? entry : entry?.path ?? "",
      )
      .filter(Boolean)
      .sort((a, b) => a.localeCompare(b));
  }, [codeTreeQuery.data]);

  if (query.isLoading && !agent) {
    return (
      <Box data-testid="tab-constraints-loading" sx={{ py: 2 }}>
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  if (query.isError && !agent) {
    return (
      <ErrorState
        title="Couldn't load constraints"
        detail={errorMessage(query.error)}
        onRetry={() => query.refetch()}
        sx={{ height: "auto", py: 6 }}
      />
    );
  }

  if (!agent) return null;

  const constraints: AgentEpochConstraints = normalizeConstraints(
    agent.epochConstraints,
  );
  const surfaces = surfacesForAgent(agent);
  const unavailableRows = unavailableSurfaceReasons(agent);
  const onCount = isCodeAgent ? constraints.surfaces.length : 0;
  const custom = isCustomConstraints(constraints);
  const currentModelKey = agent.model ? modelKey(agent.model) : null;
  const approvedKeySet = new Set(constraints.model.approved.map(modelKey));
  const suggestionsPending =
    wantProviderModels &&
    (versionValuesQuery.isLoading ||
      storedAgentQuery.isLoading ||
      (Boolean(modelListUrl) && orgModelCatalogQuery.isLoading));
  const suggestedModels = suggestedModelsForProviders(
    detectedProviders,
    catalogByProvider,
  );
  const suggestedKeySet = new Set(suggestedModels.map(modelKey));
  const modelOptions = modelOptionsFor(
    agent.model,
    constraints.model.approved,
    {
      providers: detectedProviders,
      customModels: typedModels,
      catalogByProvider,
    },
  );
  const draftModelWarning = unknownModelWarningFor(
    debouncedCustomModel,
    detectedProviders,
    catalogByProvider,
  );
  const listedModelWarnings = modelOptions
    .filter((name) => {
      const key = modelKey(name);
      return key !== currentModelKey && !suggestedKeySet.has(key);
    })
    .map((name) =>
      unknownModelWarningFor(name, detectedProviders, catalogByProvider),
    )
    .filter((warning): warning is string => Boolean(warning));
  const modelWarnings = draftModelWarning
    ? [
        draftModelWarning,
        ...listedModelWarnings.filter((w) => w !== draftModelWarning),
      ]
    : listedModelWarnings;

  const keepTypedModel = (name: string) => {
    const key = modelKey(name);
    setTypedModelsByAgent((prev) => {
      const existing = prev[agentId] ?? [];
      if (existing.some((item) => modelKey(item) === key)) return prev;
      return { ...prev, [agentId]: [...existing, name] };
    });
  };

  const savePatch = (
    patch: AgentEpochConstraintsPatch | null,
    successToast?: string,
  ) => {
    updateConstraints.mutate(patch, {
      onSuccess: () => {
        if (successToast) {
          enqueueSnackbar(successToast, { variant: "success" });
        }
      },
      onError: (err: unknown) => {
        enqueueSnackbar(
          errorMessage(err) || "Could not save constraints. Try again.",
          { variant: "error" },
        );
      },
    });
  };

  const toggleSurface = (surfaceId: EpochSurfaceId, checked: boolean) => {
    const next = checked
      ? [...new Set([...constraints.surfaces, surfaceId])]
      : constraints.surfaces.filter((id) => id !== surfaceId);
    savePatch({ surfaces: next });
  };

  const handleModelMode = (
    _: React.MouseEvent<HTMLElement>,
    nextMode: EpochModelMode | null,
  ) => {
    if (!nextMode || nextMode === constraints.model.mode) return;
    savePatch({
      model: {
        mode: nextMode,
        approved: constraints.model.approved,
      },
    });
  };

  const toggleApprovedModel = (name: string) => {
    const key = modelKey(name);
    const exists = approvedKeySet.has(key);
    if (
      exists &&
      key !== currentModelKey &&
      (!suggestedKeySet.has(key) ||
        detectedProviders.length === 0 ||
        suggestionsPending)
    ) {
      keepTypedModel(name);
    }
    const nextApproved = exists
      ? constraints.model.approved.filter((m) => modelKey(m) !== key)
      : [...constraints.model.approved, name];
    savePatch({
      model: { mode: constraints.model.mode, approved: nextApproved },
    });
  };

  const addCustomModel = () => {
    const trimmed = customModel.trim();
    if (!trimmed) return;
    setCustomModel("");
    setDebouncedCustomModel("");
    const key = modelKey(trimmed);
    if (key === currentModelKey) return;
    if (!suggestedKeySet.has(key) || suggestionsPending) {
      keepTypedModel(trimmed);
    }
    if (approvedKeySet.has(key)) return;
    savePatch({
      model: {
        mode: constraints.model.mode,
        approved: [...constraints.model.approved, trimmed],
      },
    });
  };

  const removeCustomModel = (name: string) => {
    const key = modelKey(name);
    setTypedModelsByAgent((prev) => {
      const existing = prev[agentId] ?? [];
      if (!existing.some((m) => modelKey(m) === key)) return prev;
      return {
        ...prev,
        [agentId]: existing.filter((m) => modelKey(m) !== key),
      };
    });
    if (approvedKeySet.has(key)) {
      savePatch({
        model: {
          mode: constraints.model.mode,
          approved: constraints.model.approved.filter(
            (m) => modelKey(m) !== key,
          ),
        },
      });
    }
  };

  const handleBudgetChange = (event: SelectChangeEvent<number>) => {
    const value = Number(event.target.value);
    if (Number.isFinite(value) && value > 0) {
      savePatch({ budget_credits: value });
    }
  };

  const handleMinutesChange = (event: SelectChangeEvent<string | number>) => {
    const raw = event.target.value;
    savePatch({ max_minutes: raw === SUITE_SIZED ? null : Number(raw) });
  };

  const handleReset = () => {
    setTypedModelsByAgent((prev) => {
      if (!(agentId in prev)) return prev;
      const next = { ...prev };
      delete next[agentId];
      return next;
    });
    savePatch(null, "Reset to safe defaults");
  };

  return (
    <Box data-testid="tab-constraints" sx={{ maxWidth: 960 }}>
      <Stack direction="row" alignItems="center" spacing={2} sx={{ pb: 2 }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.5}
          sx={{ flex: 1 }}
        >
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Every epoch is held to these. Nothing ships without approval.
          </Typography>
          <HintIcon text="A proposed change that breaks one is rejected, however much it helps — from the Error Feed, Debug failures or a goal." />
        </Stack>
        <Typography
          data-testid="constraints-save-status"
          sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
        >
          {updateConstraints.isPending ? "Saving…" : "Saved as you change them"}
        </Typography>
        {custom && !controlsDisabled && (
          <Button
            variant="outlined"
            size="small"
            onClick={handleReset}
            disabled={updateConstraints.isPending}
            data-testid="constraints-reset-defaults"
            sx={{ flexShrink: 0 }}
          >
            Reset to safe defaults
          </Button>
        )}
      </Stack>

      {readOnlyReason && (
        <Alert
          severity="info"
          data-testid="constraints-readonly-banner"
          sx={{ mb: 2 }}
        >
          {readOnlyReason}
        </Alert>
      )}

      <Section
        title="What it may change"
        subtitle={
          isCodeAgent
            ? `${onCount} on · switch a surface off to keep it as it is.`
            : "Epochs can't change this agent yet."
        }
      >
        <FlatCard>
          {isCodeAgent &&
            surfaces.map((surface, index) => {
              const checked = constraints.surfaces.includes(surface.id);
              return (
                <Stack
                  key={surface.id}
                  direction="row"
                  alignItems="center"
                  spacing={2}
                  data-testid={`constraint-surface-${surface.id}`}
                  sx={{
                    px: 2,
                    py: 0.75,
                    minHeight: 40,
                    borderTop: index ? "1px solid" : "none",
                    borderColor: "divider",
                  }}
                >
                  <Box sx={{ width: { xs: "auto", md: 160 }, flexShrink: 0 }}>
                    <Typography sx={{ typography: "s2", fontWeight: 500 }}>
                      {surface.label}
                    </Typography>
                  </Box>
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.5}
                    sx={{
                      flex: 1,
                      minWidth: 0,
                      display: { xs: "none", md: "flex" },
                    }}
                  >
                    <Typography
                      noWrap
                      title={surface.covers}
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      {surface.covers}
                    </Typography>
                    <HintIcon text={surface.hint} />
                  </Stack>
                  <Box sx={{ flexShrink: 0, ml: "auto" }}>
                    <Switch
                      size="small"
                      checked={checked}
                      disabled={controlsDisabled}
                      onChange={(_, next) => toggleSurface(surface.id, next)}
                      inputProps={{
                        "aria-label": `${surface.label} may change`,
                      }}
                    />
                  </Box>
                </Stack>
              );
            })}

          <Box
            sx={{
              borderTop: isCodeAgent ? "1px solid" : "none",
              borderColor: "divider",
              bgcolor: "background.neutral",
              px: 2,
              py: 1.125,
            }}
          >
            <Stack spacing={0.625}>
              {unavailableRows.map((row) => (
                <OutLine
                  key={`${row.labels.join("-")}-${row.why}`}
                  icon="solar:link-broken-linear"
                  labels={row.labels}
                  why={row.why}
                />
              ))}
              <OutLine
                icon="solar:lock-keyhole-minimalistic-linear"
                labels={[
                  "Evaluators",
                  "Hidden scenarios",
                  "Frozen world inputs",
                ]}
                why="Never changed"
                hint="They belong to the environment that tests the agent, so no Epoch can edit them."
              />
            </Stack>
          </Box>

          <Box
            sx={{
              px: 2,
              py: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Stack direction="row" alignItems="center" spacing={2}>
              <Box sx={{ width: { xs: "auto", md: 160 }, flexShrink: 0 }}>
                <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                  Never edited
                </Typography>
              </Box>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  flex: 1,
                  minWidth: 0,
                  display: { xs: "none", md: "block" },
                }}
              >
                Files no proposed change may touch
              </Typography>
            </Stack>
            <Box sx={{ mt: 0.875 }}>
              <ProtectedFilesPicker
                value={constraints.locked_paths}
                files={codeFiles}
                loading={codeTreeQuery.isLoading}
                disabled={controlsDisabled}
                onChange={(nextPaths) => savePatch({ locked_paths: nextPaths })}
              />
            </Box>
          </Box>
        </FlatCard>
      </Section>

      <Section
        title="Guardrails"
        subtitle="A proposed change that breaks one is rejected."
      >
        <FlatCard>
          <SettingRow
            first
            title="Model"
            body={
              constraints.model.mode === "approved"
                ? "May switch to an approved model"
                : `Stays ${agent.model || "as it is"}`
            }
            hint={
              constraints.model.mode === "approved"
                ? "Held to the same cost and reply time limits as any change. Never to a model off this list."
                : "An epoch never switches the model."
            }
          >
            <ToggleButtonGroup
              size="small"
              exclusive
              disabled={controlsDisabled}
              value={constraints.model.mode}
              onChange={handleModelMode}
              sx={segmentedToggleSx}
            >
              <ToggleButton value="locked">Locked</ToggleButton>
              <ToggleButton value="approved">Approved list</ToggleButton>
            </ToggleButtonGroup>
          </SettingRow>

          {constraints.model.mode === "approved" && (
            <Box sx={{ px: 2, pb: 1.25 }}>
              <Stack
                direction="row"
                flexWrap="wrap"
                alignItems="center"
                gap={0.75}
                data-testid="constraints-approved-models"
              >
                {modelOptions.map((modelName) => {
                  const key = modelKey(modelName);
                  const isCurrent = key === currentModelKey;
                  const isSuggested = suggestedKeySet.has(key);
                  const isRemovable = !isCurrent && !isSuggested;
                  const isUnknown =
                    isRemovable &&
                    Boolean(
                      unknownModelWarningFor(
                        modelName,
                        detectedProviders,
                        catalogByProvider,
                      ),
                    );
                  const selected = isCurrent || approvedKeySet.has(key);
                  return (
                    <CustomTooltip
                      key={modelName}
                      show={isCurrent}
                      type="dark"
                      title="Current model — always allowed"
                      size="small"
                      arrow
                    >
                      <Box component="span">
                        <Chip
                          size="small"
                          data-testid={`approved-model-chip-${modelName}`}
                          label={modelName}
                          clickable={!controlsDisabled && !isCurrent}
                          disabled={controlsDisabled}
                          onClick={
                            controlsDisabled || isCurrent
                              ? undefined
                              : () => toggleApprovedModel(modelName)
                          }
                          onDelete={
                            controlsDisabled || !isRemovable
                              ? undefined
                              : () => removeCustomModel(modelName)
                          }
                          icon={
                            selected ? (
                              <Iconify
                                icon={
                                  isCurrent
                                    ? "solar:lock-keyhole-minimalistic-linear"
                                    : "solar:check-linear"
                                }
                                width={14}
                              />
                            ) : undefined
                          }
                          sx={{
                            fontFamily: MONO,
                            color: "text.primary",
                            "& .MuiChip-icon": { color: "text.primary" },
                            bgcolor: "transparent",
                            border: "1px solid",
                            borderColor: isUnknown
                              ? "warning.main"
                              : selected
                                ? "text.primary"
                                : "divider",
                          }}
                        />
                      </Box>
                    </CustomTooltip>
                  );
                })}

                {!controlsDisabled && (
                  <InputBase
                    value={customModel}
                    onChange={(e) => setCustomModel(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        addCustomModel();
                      }
                    }}
                    onBlur={addCustomModel}
                    placeholder="Add model, press Enter"
                    inputProps={{ "aria-label": "Add an approved model" }}
                    sx={{
                      minWidth: 160,
                      px: 1,
                      height: 24,
                      border: "1px solid",
                      borderColor: draftModelWarning
                        ? "warning.main"
                        : "divider",
                      borderRadius: "4px",
                      "& .MuiInputBase-input": { typography: "s3", p: 0 },
                    }}
                  />
                )}
              </Stack>

              {modelWarnings.length > 0 && (
                <Stack
                  spacing={0.5}
                  data-testid="constraints-unknown-model-warning"
                  sx={{ mt: 1 }}
                >
                  {modelWarnings.map((warning) => (
                    <Stack
                      key={warning}
                      direction="row"
                      alignItems="center"
                      spacing={0.5}
                      sx={{ color: "warning.main" }}
                    >
                      <Iconify icon="solar:danger-triangle-linear" width={14} />
                      <Typography
                        sx={{ typography: "s3", color: "warning.main" }}
                      >
                        {warning}
                      </Typography>
                    </Stack>
                  ))}
                </Stack>
              )}
            </Box>
          )}

          <MustPassSection summary={agent.mustPassSummary} />
        </FlatCard>
      </Section>

      <Section
        title="Run budget"
        subtitle="Defaults for a new epoch. One epoch can still ask for more."
      >
        <FlatCard>
          <SettingRow
            first
            title="Most it may spend"
            body="Stops here with the best it found"
          >
            <Select
              size="small"
              disabled={controlsDisabled}
              value={constraints.budget_credits}
              onChange={handleBudgetChange}
              inputProps={{ "aria-label": "Default budget" }}
              sx={selectSx}
            >
              {stepsWithCurrent(
                CONSTRAINT_BUDGET_STEPS,
                constraints.budget_credits,
              ).map((credits) => (
                <MenuItem
                  key={credits}
                  value={credits}
                  sx={{ typography: "s2" }}
                >
                  {formatCredits(credits)}
                </MenuItem>
              ))}
            </Select>
          </SettingRow>

          <SettingRow
            title="Longest it may take"
            body="Stops early at this cap"
            hint="Voice runs take longer — the same cap stops them early."
          >
            <Select
              size="small"
              displayEmpty
              disabled={controlsDisabled}
              value={constraints.max_minutes ?? SUITE_SIZED}
              onChange={handleMinutesChange}
              inputProps={{ "aria-label": "Default time cap" }}
              sx={selectSx}
            >
              <MenuItem value={SUITE_SIZED} sx={{ typography: "s2" }}>
                Sized from the suite
              </MenuItem>
              {stepsWithCurrent(
                CONSTRAINT_MINUTE_STEPS,
                constraints.max_minutes,
              ).map((minutes) => (
                <MenuItem
                  key={minutes}
                  value={minutes}
                  sx={{ typography: "s2" }}
                >
                  {formatMinutes(minutes)}
                </MenuItem>
              ))}
            </Select>
          </SettingRow>
        </FlatCard>
      </Section>
    </Box>
  );
}
