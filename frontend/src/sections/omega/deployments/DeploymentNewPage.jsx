import React, { useCallback, useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Step from "@mui/material/Step";
import StepLabel from "@mui/material/StepLabel";
import Stepper from "@mui/material/Stepper";
import { useSnackbar } from "notistack";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { parseHubSource } from "./lib/hubBundle";
import HubSourceGate from "./new/HubSourceGate";
import HubDraftOwner, {
  useHubDraftRef,
  useHubDraftState,
} from "./lib/hubDraftOwner";

import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { projectWords } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import { deploymentCreateRequest } from "../code/deploymentRequests";
import { useCanManageDeployments } from "../code/manageRole";
import ShowAsCode from "../code/ShowAsCode";
import {
  newIdempotencyKey,
  retryIdempotent,
  useDeployment,
  useDeploymentList,
  useDeploymentMutation,
} from "./api/queries";
import DeploymentErrorState from "./components/DeploymentErrorState";
import DeploymentPreviewNotice from "./components/DeploymentPreviewNotice";
import DeploymentsFrame from "./components/DeploymentsFrame";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import { deploymentNameFrom } from "./lib/bundle";
import { liveRevisionOf } from "./lib/format";
import { deploymentPath, deploymentsPath } from "./lib/links";
import {
  DEFAULT_SCALING,
  DEFAULT_TRACING,
  defaultScalingForPlan,
  normalizeScaling,
  normalizeTracing,
} from "./lib/scalingTracing";
import { rowsFromEnv, settingsProblems } from "./lib/settingsForm";
import { useDeploymentPlan } from "./lib/useDeploymentPlan";
import {
  CreateError,
  DeployButton,
  DeployReview,
  DeployTracker,
} from "./new/DeployStep";
import SettingsStep from "./new/SettingsStep";
import SourceStep from "./new/SourceStep";

const STEPS = ["Source", "Settings", "Deploy"];
const EMPTY_SETTINGS = {
  name: "",
  rows: [],
  secretRefs: [],
  // Default off to match scale-to-zero (minReplicas: 0); enabling Studio
  // requires at least 1 warm replica so creation does not 409 studio_unreachable.
  studio: false,
  scaling: { ...DEFAULT_SCALING },
  tracing: { ...DEFAULT_TRACING },
};

/** One Idempotency-Key per distinct request: the same request re-sent keeps it. */
function useRequestKey(bundle, settings, env) {
  const fingerprint = JSON.stringify([
    bundle?.contentSha256,
    settings.name,
    Object.entries(env),
    settings.secretRefs,
    settings.studio,
    settings.scaling,
    settings.tracing,
  ]);
  const ref = useHubDraftRef("wizard.requestKey", { fingerprint: null, key: null });
  if (ref.current.fingerprint !== fingerprint) {
    ref.current = { fingerprint, key: newIdempotencyKey("deploy") };
  }
  return ref.current.key;
}

function Wizard({ base, initialBundle = null }) {
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const workspacePlan = useDeploymentPlan();
  const scalingTouchedRef = useHubDraftRef("wizard.scalingTouched", false);
  const hasSavedScaling = Boolean(base?.scaling || base?.scale);
  const [step, setStep] = useHubDraftState("wizard.step", 0);
  const [bundle, setBundle] = useHubDraftState("wizard.bundle", initialBundle);
  const [settings, setSettings] = useHubDraftState("wizard.settings", () => {
    if (!base) {
      return {
        ...EMPTY_SETTINGS,
        scaling: defaultScalingForPlan(workspacePlan),
        tracing: { ...DEFAULT_TRACING },
        name: initialBundle
          ? deploymentNameFrom(initialBundle.manifest.name)
          : "",
      };
    }
    const savedScaling = base.scaling || base.scale;
    const baseScaling = savedScaling
      ? normalizeScaling(savedScaling)
      : defaultScalingForPlan(workspacePlan);
    const studio =
      typeof base.studio === "boolean"
        ? base.studio
        : baseScaling.minReplicas >= 1;
    // Studio runs on replica 0, so reconcile any redeploy state where Studio
    // is enabled without a warm replica to avoid 409 studio_unreachable.
    const scaling =
      studio && baseScaling.minReplicas < 1
        ? {
            ...baseScaling,
            minReplicas: 1,
            maxReplicas: Math.max(1, baseScaling.maxReplicas),
          }
        : baseScaling;
    return {
      name: base.name,
      rows: rowsFromEnv(base.env),
      secretRefs: [...(base.secretRefs || [])],
      studio,
      scaling,
      tracing: normalizeTracing(base.tracing, base.observe),
    };
  });
  // When the workspace plan resolves asynchronously, sync untouched initial
  // scaling for new deployments or redeploys without saved scaling so the
  // wizard opens valid under the active (or fail-safe developer) plan cap.
  useEffect(() => {
    if (hasSavedScaling || scalingTouchedRef.current) return;
    const clamped = defaultScalingForPlan(workspacePlan);
    setSettings((s) => {
      const current = s.scaling || DEFAULT_SCALING;
      if (
        current.maxReplicas === clamped.maxReplicas &&
        current.minReplicas <= clamped.maxReplicas
      ) {
        return s;
      }
      return {
        ...s,
        scaling: {
          ...current,
          minReplicas: Math.min(current.minReplicas, clamped.maxReplicas),
          maxReplicas: clamped.maxReplicas,
        },
      };
    });
  }, [hasSavedScaling, workspacePlan, setSettings, scalingTouchedRef]);
  const [tracked, setTracked] = useHubDraftState("wizard.tracked", null);
  const canManage = useCanManageDeployments();
  const list = useDeploymentList();
  const existingMaxReplicas = useMemo(
    () => base?.scaling?.maxReplicas ?? base?.scale?.max ?? undefined,
    [base],
  );
  const checks = useMemo(
    () =>
      settingsProblems({
        ...settings,
        plan: workspacePlan,
        existingMaxReplicas,
      }),
    [settings, workspacePlan, existingMaxReplicas],
  );
  const key = useRequestKey(bundle, settings, checks.env);
  const existing =
    (list.data || []).find((d) => d.name === settings.name) || null;

  const create = useDeploymentMutation(
    async (api) => {
      const normalizedTracing = normalizeTracing(settings.tracing);
      const created = await api.create(
        {
          name: settings.name,
          bundle,
          env: checks.env,
          secretRefs: settings.secretRefs,
          studio: settings.studio,
          scaling: normalizeScaling(settings.scaling),
          tracing: normalizedTracing,
        },
        { idempotencyKey: key },
      );
      if (created?.id && typeof api.updateTracing === "function") {
        // Turning tracing on leaves content capture to the server default, as
        // the deployment's Settings tab does; turning it off turns capture off.
        const observePayload = normalizedTracing.enabled
          ? {
              enabled: true,
              ...(normalizedTracing.projectId
                ? { projectId: normalizedTracing.projectId }
                : {}),
              ...(normalizedTracing.projectName
                ? { projectName: normalizedTracing.projectName }
                : {}),
              sampleRate: normalizedTracing.sampleRate,
            }
          : { enabled: false, captureContent: false };
        try {
          await api.updateTracing(created.id, observePayload);
        } catch {
          // The deployment was created; say that its tracing setting was not
          // applied, and where to apply it.
          const project = normalizedTracing.projectName;
          enqueueSnackbar(
            normalizedTracing.enabled
              ? `Deployed, but tracing isn't linked to ${project || "its Observe project"} yet. Open the deployment's Settings to try again.`
              : "Deployed, but tracing couldn't be turned off yet. Open the deployment's Settings to try again.",
            { variant: "warning" },
          );
        }
      }
      return created;
    },
    {
      retry: retryIdempotent,
      onSuccess: (detail) => {
        if (detail?.id && String(detail.status || "").toLowerCase() === "live") {
          navigate(deploymentPath(detail.id), { replace: true });
          return;
        }
        setTracked({ id: detail.id, revision: detail.revision });
      },
    },
  );

  const togglePreflightTracing = (enabled) => {
    setSettings((s) => {
      const current = normalizeTracing(s.tracing);
      const fallbackName = s.name ? `deploy-${s.name}` : current.projectName;
      return {
        ...s,
        tracing: {
          ...current,
          enabled: Boolean(enabled),
          projectName: enabled ? current.projectName || fallbackName : current.projectName,
        },
      };
    });
    create.reset();
  };

  const chooseBundle = (next) => {
    setBundle(next);
    create.reset();
    if (next && !base && !settings.name) {
      const nextName = deploymentNameFrom(next.manifest.name);
      setSettings((s) => ({
        ...s,
        name: nextName,
        tracing:
          s.tracing?.enabled && !s.tracing.projectName && nextName
            ? { ...s.tracing, projectName: `deploy-${nextName}` }
            : s.tracing,
      }));
    }
  };

  const canContinue =
    step === 0 ? Boolean(bundle) : step === 1 ? checks.ok : false;
  // What Deploy would send, built only while "Show as code" is open; nothing
  // for a member, whom EE refuses a deploy (manageRole.js).
  const deployRequest = useCallback(
    () => deploymentCreateRequest({ bundle, settings, checks }, { canManage }),
    [bundle, settings, checks, canManage],
  );

  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 3, maxWidth: 880 }}
    >
      <Stepper
        activeStep={step}
        sx={{ "& .MuiStepLabel-label": { typography: "s1" } }}
      >
        {STEPS.map((label) => (
          <Step key={label}>
            <StepLabel>{label}</StepLabel>
          </Step>
        ))}
      </Stepper>
      <Box data-testid={`wizard-step-${STEPS[step].toLowerCase()}`}>
        {step === 0 && (
          <>
            <DeploymentPreviewNotice />
            <SourceStep
              bundle={bundle}
              onBundle={chooseBundle}
              tracingEnabled={Boolean(settings.tracing?.enabled)}
              onToggleTracing={togglePreflightTracing}
            />
          </>
        )}
        {step === 1 && (
          <SettingsStep
            value={settings}
            checks={checks}
            plan={workspacePlan}
            grandfatheredMaxReplicas={existingMaxReplicas}
            nameLocked={Boolean(base)}
            existing={existing}
            onChange={(next) => {
              if (next.scaling !== settings.scaling) {
                scalingTouchedRef.current = true;
              }
              setSettings(next);
              create.reset();
            }}
          />
        )}
        {step === 2 &&
          (tracked ? (
            <DeployTracker
              id={tracked.id}
              revision={tracked.revision}
              onEdit={() => {
                setTracked(null);
                create.reset();
                setStep(1);
              }}
            />
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
              <DeployReview
                bundle={bundle}
                settings={settings}
                env={checks.env}
              />
              <CreateError error={create.error} />
            </Box>
          ))}
      </Box>
      {!tracked && (
        <Box sx={{ display: "flex", justifyContent: "space-between", gap: 1 }}>
          <Button
            color="inherit"
            size="small"
            disabled={step === 0 || create.isPending}
            onClick={() => setStep(step - 1)}
          >
            Back
          </Button>
          {step < 2 ? (
            <Button
              variant="contained"
              color="primary"
              size="small"
              disabled={!canContinue}
              onClick={() => setStep(step + 1)}
              data-testid="wizard-continue"
            >
              Continue
            </Button>
          ) : (
            <DeployButton
              onClick={() => create.mutate()}
              pending={create.isPending}
              disabled={!bundle || !checks.ok || !canManage}
            />
          )}
        </Box>
      )}
      {/* One panel for every step, so it stays open and follows each
          change on Source and Settings, below the step's own buttons; it sends the wizard's own key. */}
      {!tracked && (
        <ShowAsCode
          getRequest={deployRequest}
          idempotencyKey={key}
          blockedText={
            canManage
              ? "Choose a project and valid settings to see the request Deploy would send."
              : "Only workspace owners and admins can deploy, so there is no request to show. Ask one of them to deploy this project."
          }
          testId="deploy-show-as-code"
        />
      )}
    </Box>
  );
}

Wizard.propTypes = { base: PropTypes.object, initialBundle: PropTypes.object };

/** The settings a new revision of an existing deployment starts from. */
function baseFrom(detail) {
  const revision = liveRevisionOf(detail) || (detail.revisions || [])[0] || {};
  return {
    name: detail.name,
    env: revision.env || {},
    secretRefs: revision.secretRefs || [],
    studio: revision.studio,
    scaling: detail.scaling,
    scale: detail.scale,
    tracing: detail.tracing,
    observe: detail.observe,
  };
}

function NextRevision({ id }) {
  const query = useDeployment(id);
  if (query.isLoading) return <LoadingRows />;
  if (!query.data)
    return (
      <DeploymentErrorState
        error={query.error}
        onRetry={() => query.refetch()}
      />
    );
  return <Wizard base={baseFrom(query.data)} />;
}

NextRevision.propTypes = { id: PropTypes.string.isRequired };

export default function DeploymentNewPage() {
  const [params] = useSearchParams();
  const { currentWorkspaceId } = useWorkspace();
  const hubSource = useMemo(() => {
    try { return { pin: parseHubSource(params), error: null }; }
    catch (error) { return { pin: null, error }; }
  }, [params]);
  // A conflicting Hub query is an error, never a silent redeploy preference.
  const id = params.has("hub") ? null : params.get("deployment");
  const words = projectWords(useOmegaPart(OMEGA_PART.DEPLOY_LANGGRAPH_JS));
  const frame = (node) => (
    <DeploymentsFrame
      testId="omega-tab-deployment-new"
      title={id ? "Deploy a new revision" : "New deployment"}
      description={
        id
          ? "Upload the project again with the settings this revision should run with."
          : `Deploy ${words.one}: ${words.folder}.`
      }
      back={
        id
          ? { href: deploymentPath(id), label: "Deployment" }
          : { href: deploymentsPath(), label: "Deployments" }
      }
    >
      {node}
    </DeploymentsFrame>
  );
  return (
    // Retain data, not live request-capable children, above session fallback.
    // A new workspace gets a fresh checking gate, never the old ready render.
    <HubDraftOwner key={id ? `${currentWorkspaceId}:${id}` : "new"}>
      <SessionGate key={currentWorkspaceId} fallbackFrame={frame}>
        {frame(id ? <NextRevision key={`${currentWorkspaceId}:${id}`} id={id} /> :
          <HubSourceGate
            hubRef={hubSource.pin?.ref || null}
            error={hubSource.error}
            workspaceId={currentWorkspaceId}
          >
            {(initialBundle, { workspaceChanged }) => !workspaceChanged && (
              <Wizard initialBundle={initialBundle} />
            )}
          </HubSourceGate>
        )}
      </SessionGate>
    </HubDraftOwner>
  );
}
