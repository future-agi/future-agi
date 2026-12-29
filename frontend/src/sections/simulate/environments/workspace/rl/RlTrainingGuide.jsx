import PropTypes from "prop-types";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Collapse,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import FormProvider from "src/components/hook-form";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useRlSupport } from "src/api/rl-training/support";
import {
  useLockVersion,
  useUnlockVersion,
} from "src/api/simulate-environments/versions";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { LocalSteps } from "../../buildDrawer/starts/startBits";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import LockConfirm from "../overview/LockConfirm";
import UnlockConfirm from "../overview/UnlockConfirm";
import { LOCK_COPY, lockPair } from "../overview/overview.constants";
import {
  RL_COPY,
  RL_HELP_COPY,
  RUN_WAYS,
  SNIPPETS,
  snippetValues,
  RL_ROW_COPY,
} from "./rl.constants";
import RlKeyStep from "./RlKeyStep";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";
const BOX = { border: 1, borderColor: "divider", borderRadius: 1 };

const shortDate = (at) =>
  new Date(at).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
  });

// A bar where a value lands, on the divider colour so it shows in dark too.
function Bar({ width, height = 14 }) {
  return (
    <Skeleton
      variant="rounded"
      width={width}
      height={height}
      sx={{ bgcolor: "divider" }}
    />
  );
}
Bar.propTypes = {
  width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  height: PropTypes.number,
};

export function TextLink({ children, onClick, expanded, label, sx }) {
  return (
    <Box
      component="button"
      type="button"
      onClick={onClick}
      aria-expanded={expanded}
      aria-label={label}
      sx={{
        border: 0,
        p: 0,
        background: "none",
        cursor: "pointer",
        font: "inherit",
        typography: "s2",
        fontWeight: "fontWeightMedium",
        color: "text.primary",
        textDecoration: "underline",
        flexShrink: 0,
        ...sx,
      }}
    >
      {children}
    </Box>
  );
}
TextLink.propTypes = {
  children: PropTypes.node,
  onClick: PropTypes.func,
  expanded: PropTypes.bool,
  label: PropTypes.string,
  sx: PropTypes.object,
};

const labelOf = (versions, id) =>
  (versions || []).find((version) => version.id === id)?.label;

/*
  How to train on this environment: the lock it trains on, numbered steps with the
  commands to copy, the facts a trainer needs, and which ways to train work here.
  While `loading`, the same layout shows with a bar wherever a value goes.
*/
export default function RlTrainingGuide({
  env,
  access,
  versions,
  preview,
  loading,
  refreshing,
  onGo = null,
  ready = false,
}) {
  const { canEdit, canUnlockVersion } = useSimulationAccess();
  const support = useRlSupport(env.id, { enabled: !loading && !ready });
  const lockVersion = useLockVersion(env.id);
  const unlockVersion = useUnlockVersion(env.id);
  const methods = useForm({ defaultValues: { scope: "workspace" } });
  const scope = methods.watch("scope");
  const runWays = ready
    ? RUN_WAYS.filter((one) => one.id !== "hosted")
    : RUN_WAYS;
  const [way, setWay] = useState(RUN_WAYS[0].id);
  const [lockTarget, setLockTarget] = useState(null);
  const [unlockTarget, setUnlockTarget] = useState(null);

  const locked = Boolean(access?.locked);
  const lock = access?.lock ?? null;
  const showsNewestLine = !ready && access?.locked !== false;
  // rl_available covers trainer sessions only (your agent outside); null is an older backend.
  // Unlocked, support/ already says why the outside agent can't train yet.
  const outsideOff = locked &&
    access?.rlAvailable === false && {
      supported: false,
      reason: access.unavailableReason || RL_ROW_COPY.unavailable,
    };
  // The unlock dialog names the lock's environment and scenario versions, from the versions read.
  const active = locked
    ? (versions?.lockedVersions || []).find((one) => one.id === lock?.id) ??
      null
    : null;
  // Keys made here, one per scope, fill the commands while their scope is picked, until the
  // drawer closes or New key replaces one; the secret isn't kept anywhere else.
  const [createdKeys, setCreatedKeys] = useState({});
  const createdKey = createdKeys[scope];
  const values = {
    ...snippetValues(lock),
    ...(createdKey && {
      apiKey: createdKey.apiKey,
      secretKey: createdKey.secretKey,
    }),
  };
  const lockedLine =
    locked &&
    RL_COPY.lock.lockedLine(
      lock.trainTasks,
      lock.testTasks,
      lock.rewardVersion,
    );
  const heldOut = support.data?.heldOut;
  const heldOutOff = ready
    ? !loading && (lock?.testTasks ?? 0) === 0 && RL_COPY.steps.heldOut.off
    : support.isError || (heldOut && heldOut.available == null)
      ? RL_COPY.steps.heldOut.unknown
      : heldOut?.available === false &&
        (heldOut.reason || RL_COPY.steps.heldOut.off);
  const failed = (error) =>
    enqueueSnackbar(errorMessage(error), { variant: "error" });

  const openLock = () =>
    setLockTarget({
      lock: {
        environmentVersionId: preview.environmentVersionId,
        suiteVersionId: preview.suiteVersionId,
      },
      pair: lockPair(
        labelOf(versions?.environment, preview.environmentVersionId),
        labelOf(versions?.suite, preview.suiteVersionId),
      ),
      // The split that freezes, when the preview has it.
      body:
        preview.train != null && preview.test != null
          ? `${RL_HELP_COPY.locks.split(preview.train, preview.test)}. ${LOCK_COPY.lockBody}`
          : LOCK_COPY.lockBody,
    });

  const steps = [
    {
      title: RL_COPY.steps.install.title,
      body: RL_COPY.steps.install.body,
      cmd: SNIPPETS.install(),
    },
    {
      title: RL_COPY.steps.key.title,
      body: RL_COPY.steps.key.body,
      extra: (
        <FormProvider
          methods={methods}
          onSubmit={(event) => event.preventDefault()}
        >
          <RlKeyStep
            envId={ready ? "" : env.id}
            envName={env.name}
            locked={locked}
            canEdit={canEdit}
            scope={scope}
            loading={loading}
            trainerKey={access?.trainerKey ?? null}
            workspaceOnly={ready}
            onCreated={(key) =>
              setCreatedKeys((keys) => ({ ...keys, [scope]: key }))
            }
          />
        </FormProvider>
      ),
      cmd: SNIPPETS.keys(values),
    },
    {
      title: RL_COPY.steps.run.title,
      body: RL_COPY.steps.run.body,
      extra: (
        <ToggleButtonGroup
          exclusive
          size="small"
          value={way}
          onChange={(_, next) => next && setWay(next)}
          aria-label={RL_COPY.steps.run.title}
          sx={{ mb: 1 }}
        >
          {runWays.map((one) => (
            <ToggleButton key={one.id} value={one.id}>
              {one.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      ),
      cmd: SNIPPETS[way](values),
    },
    {
      title: RL_COPY.steps.labels.title,
      body: RL_COPY.steps.labels.body,
      cmd: SNIPPETS.labels(values),
    },
    {
      title: RL_COPY.steps.heldOut.title,
      body: RL_COPY.steps.heldOut.body,
      // Held-out switched off here: support/'s reason in place of the snippet.
      ...(heldOutOff
        ? {
            extra: (
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {heldOutOff}
              </Typography>
            ),
          }
        : {
            cmd: SNIPPETS.heldOut(values),
            loading: ready ? loading : support.isPending,
          }),
    },
  ];

  const endpoint = locked
    ? [RL_COPY.facts.endpoint, lock?.baseUrl || "—", true]
    : [RL_COPY.facts.endpoint, RL_COPY.facts.endpointAfterLock];
  const facts = [
    loading ? [RL_COPY.facts.endpoint, null] : endpoint,
    [RL_COPY.facts.toolFormat, RL_COPY.facts.toolFormatValue],
  ];

  return (
    <Stack spacing={2.5}>
      <Stack
        direction="row"
        spacing={1.25}
        alignItems="flex-start"
        sx={{ ...BOX, p: 1.5 }}
      >
        <Iconify
          icon="solar:lock-keyhole-linear"
          width={14}
          sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {loading ? (
            <Stack spacing={0.75} sx={{ py: 0.25 }}>
              <Bar width="45%" />
              <Bar width="80%" height={12} />
              {showsNewestLine && <Bar width="90%" height={11} />}
              {showsNewestLine && <Bar width="35%" height={11} />}
            </Stack>
          ) : (
            <>
              <Typography
                sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
              >
                {locked
                  ? RL_COPY.lock.lockedTitle(
                      lock.label,
                      lock.lockedAt && shortDate(lock.lockedAt),
                    )
                  : RL_COPY.lock.openTitle}
              </Typography>
              {locked ? (
                // One line, as its skeleton holds, so big task counts don't push the steps down.
                <>
                  <OverflowTooltip title={lockedLine}>
                    <Typography
                      noWrap
                      sx={{ typography: "s1", color: "text.tertiary" }}
                    >
                      {lockedLine}
                    </Typography>
                  </OverflowTooltip>
                  {showsNewestLine && (
                    <Typography
                      sx={{ typography: "s1", color: "text.tertiary" }}
                    >
                      {RL_COPY.lock.newestLine}
                    </Typography>
                  )}
                </>
              ) : (
                <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
                  {preview?.canLock
                    ? RL_COPY.lock.openLine
                    : preview?.refusal?.message || RL_COPY.lock.cantLock}
                </Typography>
              )}
            </>
          )}
        </Box>
        {!loading &&
          !ready &&
          (locked
            ? canUnlockVersion &&
              // A locked benchmark release refuses Unlock (409), so it isn't offered.
              !env.benchmarkRelease?.isLocked &&
              active && (
                <TextLink
                  onClick={() =>
                    setUnlockTarget({
                      label: active.label,
                      environmentLabel: active.environmentLabel,
                      suiteLabel: active.suiteLabel,
                      id: active.id,
                    })
                  }
                >
                  {LOCK_COPY.unlock}
                </TextLink>
              )
            : canEdit &&
              (preview?.canLock ? (
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  // only the refetch after this lock, not any reader's refetch
                  disabled={
                    lockVersion.isPending ||
                    (lockVersion.isSuccess && refreshing)
                  }
                  onClick={openLock}
                  startIcon={
                    lockVersion.isPending ? (
                      <CircularProgress size={12} color="inherit" />
                    ) : (
                      <Iconify icon="solar:lock-keyhole-linear" width={13} />
                    )
                  }
                  sx={{ flexShrink: 0 }}
                >
                  {LOCK_COPY.lock}
                </Button>
              ) : (
                <TextLink onClick={() => onGo("overview")}>
                  {RL_COPY.lock.viewChecks}
                </TextLink>
              )))}
      </Stack>

      <LocalSteps
        steps={steps.map((step) =>
          createdKey && step.cmd?.includes(createdKey.secretKey)
            ? { ...step, blocked: true }
            : step,
        )}
        dense
        loading={loading}
      />

      <Box
        sx={{ ...BOX, "& > * + *": { borderTop: 1, borderColor: "divider" } }}
      >
        {facts.map(([label, value, code]) => (
          <Stack
            key={label}
            direction="row"
            alignItems="flex-start"
            spacing={1.5}
            sx={{ px: 1.5, py: 0.75 }}
          >
            <Typography
              sx={{
                typography: "s1",
                color: "text.tertiary",
                width: 96,
                flexShrink: 0,
              }}
            >
              {label}
            </Typography>
            {value == null ? (
              <Bar width="60%" height={12} />
            ) : (
              <Typography
                sx={{
                  typography: "s1",
                  color: "text.secondary",
                  minWidth: 0,
                  wordBreak: "break-all",
                  ...(code && { fontFamily: MONO }),
                }}
              >
                {value}
              </Typography>
            )}
          </Stack>
        ))}
      </Box>

      {!ready && <WaysToTrain support={support} outsideOff={outsideOff} />}

      <LockConfirm
        target={lockTarget}
        onClose={() => setLockTarget(null)}
        onConfirm={(pair) => {
          setLockTarget(null);
          lockVersion.mutate(pair, { onError: failed });
        }}
      />
      <UnlockConfirm
        target={unlockTarget}
        onClose={() => setUnlockTarget(null)}
        onConfirm={() => {
          const lockedVersionId = unlockTarget.id;
          setUnlockTarget(null);
          unlockVersion.mutate({ lockedVersionId }, { onError: failed });
        }}
      />
    </Stack>
  );
}
RlTrainingGuide.propTypes = {
  env: PropTypes.object.isRequired,
  access: PropTypes.object,
  versions: PropTypes.object,
  preview: PropTypes.object,
  loading: PropTypes.bool,
  // rl-access is reading again (after a lock): Lock waits, so it can't send twice.
  refreshing: PropTypes.bool,
  // Leaves the drawer for a workspace tab (View checks goes to Overview).
  onGo: PropTypes.func,
  // Ready environment mode: workspace-only key, no hosted run way or workspace lock controls.
  ready: PropTypes.bool,
};

const WAYS = RL_COPY.ways;

const wayStatus = (way) => {
  if (way.supported) return WAYS.supported;
  return way.reason ? `${WAYS.notSupported}. ${way.reason}` : WAYS.notSupported;
};

// What each way needs, and whether it works here, from support/; outsideOff (rl-access says
// trainer sessions can't run) overrides support/'s outside agent.
function WaysToTrain({ support, outsideOff }) {
  const [open, setOpen] = useState(false);
  const reduce = usePrefersReducedMotion();
  const data = support.data && {
    ...support.data,
    ...(outsideOff && { outsideAgent: outsideOff }),
  };
  const cell = { px: 1.5, py: 0.75, typography: "s3", minWidth: 0 };
  const status = (way) =>
    support.isPending ? <Bar width="70%" height={12} /> : wayStatus(data[way]);
  // A failed read says so once, across both columns.
  const here = support.isLoadingError
    ? [
        <Box key="error" component="span" sx={{ color: "text.secondary" }}>
          {WAYS.loadError}{" "}
          <TextLink onClick={() => support.refetch()}>{RL_COPY.retry}</TextLink>
        </Box>,
      ]
    : [status("outsideAgent"), status("hostedAgent")];
  const rows = [
    [WAYS.needs, WAYS.needsOutside, WAYS.needsHosted],
    [WAYS.worksWhen, WAYS.worksOutside, WAYS.worksHosted],
    [WAYS.here, ...here],
  ];
  const unplayable = data?.unservedScenarios ?? [];
  return (
    <Box>
      <Typography
        sx={{ typography: "s1", fontWeight: "fontWeightSemiBold", mb: 1 }}
      >
        {WAYS.title}
      </Typography>
      <Box
        sx={{
          ...BOX,
          display: "grid",
          gridTemplateColumns: "96px 1fr 1fr",
        }}
      >
        <Box sx={cell} />
        {[WAYS.outside, WAYS.hosted].map((head) => (
          <Typography
            key={head}
            sx={{ ...cell, fontWeight: "fontWeightMedium" }}
          >
            {head}
          </Typography>
        ))}
        {rows.flatMap(([label, ...values]) => [
          <Typography
            key={label}
            sx={{
              ...cell,
              color: "text.secondary",
              borderTop: 1,
              borderColor: "divider",
            }}
          >
            {label}
          </Typography>,
          ...values.map((value, index) => (
            <Box
              key={`${label}-${index}`}
              sx={{
                ...cell,
                color: "text.primary",
                borderTop: 1,
                borderColor: "divider",
                ...(values.length === 1 && { gridColumn: "span 2" }),
              }}
            >
              {value}
            </Box>
          )),
        ])}
      </Box>
      <Typography sx={{ typography: "s3", color: "text.secondary", mt: 1 }}>
        {WAYS.rules}
      </Typography>
      {data?.outsideAgent.supported && !data.unservedKnown && (
        <Typography sx={{ typography: "s3", color: "text.secondary", mt: 1 }}>
          {WAYS.unservedUnknown}
        </Typography>
      )}
      {unplayable.length > 0 && (
        <Box sx={{ mt: 1.5 }}>
          <ButtonBase
            onClick={() => setOpen((was) => !was)}
            aria-expanded={open}
            sx={{
              gap: 0.5,
              borderRadius: 0.5,
              typography: "s3",
              fontWeight: "fontWeightMedium",
            }}
          >
            {WAYS.unplayable(unplayable.length)}
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={13}
              sx={{
                transform: open ? "rotate(180deg)" : "none",
                transition: (theme) => theme.transitions.create("transform"),
                "@media (prefers-reduced-motion: reduce)": {
                  transition: "none",
                },
              }}
            />
          </ButtonBase>
          <Collapse in={open} timeout={reduce ? 0 : "auto"} unmountOnExit>
            <Stack spacing={0.25} sx={{ pt: 0.5 }}>
              {unplayable.map((row) => (
                <Typography
                  key={row.scenario}
                  sx={{ typography: "s3", color: "text.secondary" }}
                >
                  {row.reason
                    ? `${row.scenario} · ${row.reason}`
                    : row.scenario}
                </Typography>
              ))}
            </Stack>
          </Collapse>
        </Box>
      )}
    </Box>
  );
}
WaysToTrain.propTypes = {
  support: PropTypes.object.isRequired,
  outsideOff: PropTypes.oneOfType([PropTypes.object, PropTypes.bool]),
};
