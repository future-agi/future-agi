import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Step from "@mui/material/Step";
import StepLabel from "@mui/material/StepLabel";
import Stepper from "@mui/material/Stepper";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { parseHubSource } from "./lib/hubBundle";
import HubSourceGate from "./new/HubSourceGate";
import HubDraftOwner, {
  useHubDraftRef,
  useHubDraftState,
} from "./lib/hubDraftOwner";

import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { projectWords } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import DeployFromTerminal from "../code/DeployFromTerminal";
import { deploymentCreateRequest } from "../code/deploymentRequests";
import { useCanManageDeployments } from "../code/manageRole";
import ShowAsCode from "../code/ShowAsCode";
import { isUncertain } from "./api/idempotency";
import {
  isTransient,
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
import { ConfirmDangerDialog } from "./detail/settings/SettingsPrimitives";
import { deploymentNameFrom } from "./lib/bundle";
import { deploymentPath, deploymentsPath } from "./lib/links";
import { lowerMaximumQuestion } from "./lib/lowerMaximum";
import { tracesAreSent } from "./lib/observeState";
import {
  deployInput,
  formSettings,
  loweredMaximum,
  noEdits,
  recordEdits,
  redeployBase,
} from "./lib/redeploy";
import { replicaCapOf, saysReplicaLimit } from "./lib/scalingTracing";
import { settingsProblems } from "./lib/settingsForm";
import { isNotSent } from "./lib/switchover";
import { useDeploymentLimits } from "./lib/useDeploymentLimits";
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
const NO_DRAFT = { fingerprint: null, key: null };

/**
 * One Idempotency-Key per distinct request: the same request re-sent keeps it.
 * `input` is what Deploy sends (lib/redeploy.js), whole, so nothing that
 * changes the request can keep an old key. `resent`: that request was sent
 * before and got no clear answer, so it may have been done.
 */
function useRequestKey(input) {
  const ref = useHubDraftRef("wizard.requestKey", NO_DRAFT);
  const fingerprint = JSON.stringify({
    ...input,
    bundle: input.bundle?.contentSha256,
  });
  if (ref.current.fingerprint !== fingerprint) {
    ref.current = { fingerprint, key: newIdempotencyKey("deploy") };
  }
  const renew = useCallback(() => {
    ref.current = NO_DRAFT;
  }, [ref]);
  const { key } = ref.current;
  const noteAnswer = useCallback(
    (isLost) => {
      if (ref.current.key === key) ref.current.resent = isLost;
    },
    [ref, key],
  );
  return { key, renew, resent: Boolean(ref.current.resent), noteAnswer };
}

/**
 * The deployment this form adds a version to, or null for a new name. It is
 * the one the page's link names (`linked`), or the one that already has the
 * typed name; either way its detail carries the settings to start from.
 * `lookup` says whether that is known yet: a name that could not be checked is
 * never treated as new, because EE would replace the settings of a deployment
 * that has it.
 */
function useRedeployTarget(linked, name) {
  const list = useDeploymentList();
  const named = (list.data || []).find((d) => d.name === name) || null;
  const target = linked || named;
  const detail = useDeployment(target?.id);
  const base = useMemo(
    () => (target && detail.data ? redeployBase(detail.data) : null),
    [target, detail.data],
  );
  const read = target ? detail : list;
  const state = read.data ? "ready" : read.error ? "failed" : "reading";
  return {
    existing: named || linked,
    base,
    lookup: {
      state,
      name: target?.name,
      error: read.error,
      retry: () => read.refetch(),
    },
  };
}

function Wizard({ linked = null, initialBundle = null }) {
  const navigate = useNavigate();
  const workspacePlan = useDeploymentPlan();
  const { limits: newLimits, reread: rereadLimits } = useDeploymentLimits();
  const [step, setStep] = useHubDraftState("wizard.step", 0);
  const [bundle, setBundle] = useHubDraftState("wizard.bundle", initialBundle);
  const [edits, setEdits] = useHubDraftState("wizard.edits", () =>
    noEdits(
      linked?.name ??
        (initialBundle ? deploymentNameFrom(initialBundle.manifest.name) : ""),
    ),
  );
  const {
    existing,
    base: current,
    lookup,
  } = useRedeployTarget(linked, edits.name);
  // What the deployment's own detail says counts first, limit by limit.
  const serverLimits = { ...newLimits, ...current?.limits };
  // Its number of replicas counts only with the word whose limit it is, and
  // then the plan that the page reads adds nothing.
  const isOwnLimit = saysReplicaLimit(current?.limits);
  const { maxReplicas: replicaLimit, limitedBy } = isOwnLimit
    ? current.limits
    : newLimits;
  const plan = isOwnLimit ? null : workspacePlan;
  const currentCap = useMemo(
    () => replicaCapOf({ limit: replicaLimit, limitedBy, plan }),
    [replicaLimit, limitedBy, plan],
  );
  // The review shows, and Deploy sends, the settings and the server's limits as
  // they were read when the review opened; a version that appears meanwhile is
  // said, not mixed in, and the server still decides over its limits.
  const [reviewed, setReviewed] = useHubDraftState("wizard.reviewed", null);
  const reviewing = step === 2 && reviewed !== null;
  const now = {
    id: existing?.id ?? null,
    base: current,
    replicaCap: currentCap,
    envTotalBytes: serverLimits.envTotalBytes,
  };
  const { id, base, replicaCap, envTotalBytes } = reviewing ? reviewed : now;
  const settings = useMemo(
    () => formSettings(edits, base, replicaCap, id),
    [edits, base, replicaCap, id],
  );
  const [tracked, setTracked] = useHubDraftState("wizard.tracked", null);
  const canManage = useCanManageDeployments();
  const existingMaxReplicas =
    base?.scaling?.maxReplicas ?? base?.scaling?.max ?? undefined;
  const checks = useMemo(
    () =>
      settingsProblems({
        ...settings,
        planCap: replicaCap.cap,
        capFrom: replicaCap.from,
        existingMaxReplicas,
        envTotalBytes,
      }),
    [settings, replicaCap, existingMaxReplicas, envTotalBytes],
  );
  const input = useMemo(
    () => deployInput({ bundle, settings, checks }),
    [bundle, settings, checks],
  );
  const { key, renew: renewKey, resent, noteAnswer } = useRequestKey(input);
  const replicaFiles = base?.replicaFiles ?? newLimits.replicaFiles;
  const tracesSent = tracesAreSent(newLimits, base?.observe);
  // Undefined on an older server: then the page is offered as before.
  const studioPage = newLimits.studioPage;

  const create = useDeploymentMutation(
    async (api) => {
      try {
        const detail = await api.create(input, { idempotencyKey: key });
        noteAnswer(false);
        return detail;
      } catch (error) {
        if (isUncertain(error) && !isNotSent(error)) noteAnswer(true);
        throw error;
      }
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
      // The limits the review was held to may be the reason: Settings shows
      // today's, from both places that say them. Not awaited, so the refusal
      // shows at once.
      onError: () => {
        rereadLimits();
        if (existing) lookup.retry();
      },
    },
  );

  // Asked once for each request: the same one is sent again without a word.
  // The server counts what the replicas keep only for a change of the limits
  // alone, so the question names no numbers here.
  const lowered = loweredMaximum(input.scaling, current);
  const [question, setQuestion] = useState({ open: false, answered: null });
  const handleDeploy = () => {
    if (!lowered || question.answered === key) create.mutate();
    else setQuestion({ open: true, answered: null });
  };
  const handleDeployAnyway = () => {
    // It can still be pressed while it fades out: answered once.
    if (!question.open) return;
    setQuestion({ open: false, answered: key });
    if (ready) create.mutate();
  };
  const words =
    lowered &&
    lowerMaximumQuestion({ name: settings.name, replicaCap, ...lowered });

  const change = (next) => {
    setEdits((previous) => recordEdits(previous, settings, next));
    create.reset();
  };

  const togglePreflightTracing = (enabled) =>
    change({ ...settings, tracing: { ...settings.tracing, enabled } });

  const chooseBundle = (next) => {
    setBundle(next);
    create.reset();
    if (next && !settings.name)
      setEdits((previous) => ({
        ...previous,
        name: deploymentNameFrom(next.manifest.name),
      }));
  };

  // What the review was read from is no longer what runs: another deploy, a
  // roll back, or a deployment that took this name meanwhile. Not after a send
  // whose answer was lost: that request may be the new version itself, and
  // sending it again under its key is safe. The same when the next send only
  // had to wait for a confirmation.
  const outdated =
    reviewing &&
    !create.isPending &&
    !isTransient(create.error) &&
    !(resent && isReauthNeeded(create.error)) &&
    ((existing?.id ?? null) !== id ||
      (lookup.state === "ready" && current?.revision !== base?.revision));
  const ready = checks.ok && (reviewing ? !outdated : lookup.state === "ready");
  const canContinue = step === 0 ? Boolean(bundle) : step === 1 ? ready : false;
  // What Deploy would send, built only while "Show as code" is open; nothing
  // for a member, whom EE refuses a deploy (manageRole.js).
  const deployRequest = useCallback(
    () =>
      ready
        ? deploymentCreateRequest({ bundle, settings, checks }, { canManage })
        : null,
    [bundle, settings, checks, canManage, ready],
  );

  // The same version for `omega deploy`, as far as the form says it already.
  const project = checks.ok
    ? {
        name: input.name,
        env: input.env,
        secretRefs: input.secretRefs,
        studio: input.studio,
        notKept: checks.keepEnv,
      }
    : { name: linked?.name };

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
      {!canManage && (
        <Alert severity="info" data-testid="deploy-needs-admin">
          Only owners and admins of the organization can deploy. Ask one of them
          to deploy this project.
        </Alert>
      )}
      <Box data-testid={`wizard-step-${STEPS[step].toLowerCase()}`}>
        {step === 0 && (
          <>
            <DeploymentPreviewNotice />
            <SourceStep
              bundle={bundle}
              onBundle={chooseBundle}
              tracingEnabled={Boolean(settings.tracing?.enabled)}
              tracingSavedOn={base?.observe?.enabled === true}
              onToggleTracing={togglePreflightTracing}
              tracesSent={tracesSent}
              installsPackages={newLimits.installsPackages}
              hasPython={newLimits.hasPython}
              project={project}
            />
          </>
        )}
        {step === 1 && (
          <SettingsStep
            value={settings}
            checks={checks}
            plan={plan}
            replicaLimit={replicaLimit}
            limitedBy={limitedBy}
            grandfatheredMaxReplicas={existingMaxReplicas}
            replicaFiles={replicaFiles}
            tracesSent={tracesSent}
            studioPage={studioPage}
            hostOnly={base?.hostOnly}
            nameLocked={Boolean(linked)}
            existing={existing}
            switchover={current?.switchover}
            lookup={lookup}
            onChange={change}
          />
        )}
        {step === 2 &&
          (tracked ? (
            <DeployTracker
              id={tracked.id}
              revision={tracked.revision}
              onEdit={() => {
                setTracked(null);
                // Deploying again after a failed version is a new request.
                renewKey();
                create.reset();
                setStep(1);
              }}
            />
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
              <DeployReview
                bundle={bundle}
                settings={settings}
                checks={checks}
                replicaFiles={replicaFiles}
                tracesSent={tracesSent}
                studioPage={studioPage}
              />
              {outdated && (
                <Alert severity="warning" data-testid="review-outdated">
                  {settings.name} changed after this review opened. Go back to
                  Settings to see what it runs with now, then deploy.
                </Alert>
              )}
              <CreateError
                error={create.error}
                resent={resent}
                names={[...Object.keys(checks.env), ...settings.secretRefs]}
              />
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
              onClick={() => {
                // A review opened again asks for a new answer: an earlier
                // refusal was for the request as it was then.
                if (step === 1) {
                  setReviewed(now);
                  create.reset();
                }
                setStep(step + 1);
              }}
              data-testid="wizard-continue"
            >
              Continue
            </Button>
          ) : (
            <DeployButton
              onClick={handleDeploy}
              pending={create.isPending}
              disabled={!bundle || !ready || !canManage}
            />
          )}
        </Box>
      )}
      <ConfirmDangerDialog
        open={question.open}
        title={words?.title ?? ""}
        description={words?.description ?? ""}
        confirmLabel="Deploy and lower the maximum"
        onClose={() => setQuestion({ open: false, answered: null })}
        onConfirm={handleDeployAnyway}
        testId="deploy-lower-dialog"
      />
      {/* One panel for every step, so it stays open and follows each
          change on Source and Settings, below the step's own buttons; it sends the wizard's own key. */}
      {!tracked && (
        <ShowAsCode
          getRequest={deployRequest}
          idempotencyKey={key}
          blockedText={
            canManage
              ? "Choose a project and valid settings to see the request Deploy would send."
              : "Only owners and admins of the organization can deploy, so there is no request to show. Ask one of them to deploy this project."
          }
          testId="deploy-show-as-code"
          lead={<DeployFromTerminal project={project} />}
        />
      )}
    </Box>
  );
}

Wizard.propTypes = {
  /** The detail of the deployment the page's link names. */
  linked: PropTypes.object,
  initialBundle: PropTypes.object,
};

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
  return <Wizard linked={query.data} />;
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
