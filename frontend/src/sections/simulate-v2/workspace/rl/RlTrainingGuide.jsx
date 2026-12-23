import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  MenuItem,
  Select,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import LocalSteps from "../../environments/LocalSteps";
import {
  activeKeyOf,
  canLockSplit,
  checksStateOf,
  rewardLabelOf,
  rlKeyPatch,
  rlUnavailableReasonOf,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { envSlugOf } from "../../_mock/rlRuns";
import { rlWaysOf, unservedScenariosOf } from "../../_mock/rlWays";
import { useRoleGates } from "../../_mock/previewRole";
import RlLockDialog from "./RlLockDialog";
import RlUnlockDialog from "./RlUnlockDialog";
import { RlNewKeyDialog } from "./RlKeyDialogs";
import { Gate, TextLink } from "./RlParts";
import { dateText, permReasonsOf } from "./rlFormat";
import {
  RL_BASE_URL,
  RL_COPY,
  RUN_WAYS,
  SNIPPETS,
  snippetValues,
} from "./rlCopy";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";
const BOX = { border: 1, borderColor: "divider", borderRadius: 1 };
const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};
const KEY = RL_COPY.key;

const randomOf = (n) =>
  Array.from({ length: n }, () =>
    "abcdefghijklmnopqrstuvwxyz0123456789".charAt(
      Math.floor(Math.random() * 36),
    ),
  ).join("");

/*
  How to train on this environment, as dev ships it: the lock it trains on,
  numbered steps with the commands to copy, the facts a trainer needs, and
  which ways to train work here.
*/
export default function RlTrainingGuide({ env, envState, patch, onGo }) {
  const perm = permReasonsOf(useRoleGates());
  const [dialog, setDialog] = useState(null);
  const [scope, setScope] = useState("workspace");
  const [way, setWay] = useState(RUN_WAYS[0].id);
  // Keys made here, one per scope, fill the commands while their scope is
  // picked, until the drawer closes; the secret isn't kept anywhere else.
  const [createdKeys, setCreatedKeys] = useState({});
  const [shownKey, setShownKey] = useState(null);
  const shown = (label) => envLabelOf(env, envState, label);
  const locked = envState?.lockedRelease || null;
  const st = checksStateOf(env, envState);
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const canLock = !!patch && st.ready && !unsaved && canLockSplit(envState);
  const key = activeKeyOf(envState);
  const keyLive = !!key && !key.revokedAt;
  const createdKey = createdKeys[scope];
  const values = {
    ...snippetValues(envSlugOf(env)),
    ...(createdKey && {
      apiKey: createdKey.apiKey,
      secretKey: createdKey.secretKey,
    }),
  };

  const createKey = () => {
    const made = {
      apiKey: `fi_rl_${randomOf(24)}`,
      secretKey: `fi_sk_${randomOf(32)}`,
      scope,
    };
    patch(rlKeyPatch(envState, "train", made.apiKey.slice(-4)));
    setCreatedKeys((keys) => ({ ...keys, [scope]: made }));
    setShownKey(made);
    setDialog("key");
  };

  const keyReason = !locked ? KEY.lockFirst : perm.key || "";
  const keyStep = (
    <Box sx={{ mb: 1 }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minHeight: 30 }}
      >
        <Typography
          sx={{
            typography: "s3",
            ...(keyLive && { fontFamily: MONO }),
            color: "text.secondary",
            flexShrink: 0,
          }}
        >
          {keyLive ? key.masked : KEY.none}
        </Typography>
        {patch && (
          <Select
            size="small"
            value={scope}
            onChange={(event) => setScope(event.target.value)}
            inputProps={{ "aria-label": KEY.scopeLabel }}
            sx={{
              flex: "0 1 300px",
              minWidth: 0,
              "& .MuiSelect-select": { typography: "s2", py: 0.5 },
            }}
          >
            <MenuItem value="workspace" sx={{ typography: "s2" }}>
              {KEY.scopeWorkspace}
            </MenuItem>
            <MenuItem value="environment" sx={{ typography: "s2" }}>
              {KEY.scopeEnvironment(env.name)}
            </MenuItem>
          </Select>
        )}
        {patch && (
          <Tooltip arrow title={keyReason}>
            <span>
              <Button
                size="small"
                variant="outlined"
                disabled={!!keyReason}
                onClick={createKey}
                sx={OUTLINE}
              >
                {keyLive ? KEY.renew : KEY.create}
              </Button>
            </span>
          </Tooltip>
        )}
      </Stack>
      {patch && keyLive && (
        <Typography sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}>
          {KEY.earlier}
        </Typography>
      )}
    </Box>
  );

  const steps = [
    {
      title: RL_COPY.steps.install.title,
      body: RL_COPY.steps.install.body,
      cmd: SNIPPETS.install(),
    },
    {
      title: RL_COPY.steps.key.title,
      body: RL_COPY.steps.key.body(scope, env.name),
      extra: keyStep,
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
          {RUN_WAYS.map((one) => (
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
      cmd: SNIPPETS.heldOut(values),
    },
  ];

  const lockedLine =
    locked &&
    RL_COPY.lock.lockedLine(
      locked.splits.train.length,
      locked.splits.test.length,
      rewardLabelOf(locked.rewardVersion),
    );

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
          <Typography sx={{ typography: "s1", fontWeight: 500 }}>
            {locked
              ? RL_COPY.lock.lockedTitle(
                  shown(locked.version),
                  dateText(locked.at),
                )
              : RL_COPY.lock.openTitle}
          </Typography>
          <Typography
            noWrap={!!locked}
            sx={{ typography: "s1", color: "text.tertiary" }}
          >
            {locked
              ? lockedLine
              : canLock
                ? RL_COPY.lock.openLine
                : RL_COPY.lock.cantLock}
          </Typography>
        </Box>
        {locked
          ? patch && (
              <Gate reason={perm.unlock}>
                <TextLink
                  disabled={!!perm.unlock}
                  onClick={() => setDialog("unlock")}
                >
                  Unlock
                </TextLink>
              </Gate>
            )
          : patch &&
            (canLock ? (
              <Tooltip arrow title={perm.lock}>
                <span>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    disabled={!!perm.lock}
                    onClick={() => setDialog("lock")}
                    startIcon={
                      <Iconify icon="solar:lock-keyhole-linear" width={13} />
                    }
                    sx={{ flexShrink: 0 }}
                  >
                    Lock versions
                  </Button>
                </span>
              </Tooltip>
            ) : (
              <TextLink onClick={() => onGo("overview")}>
                {RL_COPY.lock.viewChecks}
              </TextLink>
            ))}
      </Stack>

      <LocalSteps steps={steps} />

      <Box
        sx={{ ...BOX, "& > * + *": { borderTop: 1, borderColor: "divider" } }}
      >
        {[
          [RL_COPY.facts.endpoint, RL_BASE_URL, true],
          [RL_COPY.facts.toolFormat, RL_COPY.facts.toolFormatValue],
        ].map(([label, value, code]) => (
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
          </Stack>
        ))}
      </Box>

      <WaysToTrain
        env={env}
        envState={envState}
        refusal={locked ? rlUnavailableReasonOf(env) : null}
      />

      {dialog === "lock" && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(st.version)}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog === "unlock" && locked && (
        <RlUnlockDialog
          envState={envState}
          patch={patch}
          version={shown(locked.version)}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog === "key" && shownKey && (
        <RlNewKeyDialog
          apiKey={shownKey.apiKey}
          secretKey={shownKey.secretKey}
          body={RL_COPY.dialog.body(shownKey.scope, env.name)}
          onClose={() => setDialog(null)}
        />
      )}
    </Stack>
  );
}
RlTrainingGuide.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no lock, unlock or key. */
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
};

const WAYS = RL_COPY.ways;

const wayStatus = (way) => {
  if (way.enabled) return WAYS.supported;
  return way.reason ? `${WAYS.notSupported}. ${way.reason}` : WAYS.notSupported;
};

// What each way needs, and whether it works here.
function WaysToTrain({ env, envState, refusal }) {
  const [open, setOpen] = useState(false);
  const ways = rlWaysOf(env, envState);
  // Locked but refused (voice): dev marks only your agent outside, with why.
  const way = ways.find((w) => w.id === "whole_agent");
  const outside = refusal ? { ...way, enabled: false, reason: refusal } : way;
  const hosted = ways.find((w) => w.id === "train_my_model");
  const cell = { px: 1.5, py: 0.75, typography: "s3", minWidth: 0 };
  const rows = [
    [WAYS.needs, WAYS.needsOutside, WAYS.needsHosted],
    [WAYS.worksWhen, WAYS.worksOutside, WAYS.worksHosted],
    [WAYS.here, wayStatus(outside), wayStatus(hosted)],
  ];
  const unplayable = unservedScenariosOf(env, envState);
  return (
    <Box>
      <Typography sx={{ typography: "s1", fontWeight: 600, mb: 1 }}>
        {WAYS.title}
      </Typography>
      <Box
        sx={{ ...BOX, display: "grid", gridTemplateColumns: "96px 1fr 1fr" }}
      >
        <Box sx={cell} />
        {[WAYS.outside, WAYS.hosted].map((head) => (
          <Typography key={head} sx={{ ...cell, fontWeight: 500 }}>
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
      {unplayable.length > 0 && (
        <Box sx={{ mt: 1.5 }}>
          <ButtonBase
            onClick={() => setOpen((was) => !was)}
            aria-expanded={open}
            sx={{
              gap: 0.5,
              borderRadius: 0.5,
              typography: "s3",
              fontWeight: 500,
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
          <Collapse in={open} unmountOnExit>
            <Stack spacing={0.25} sx={{ pt: 0.5 }}>
              {unplayable.map((row) => (
                <Typography
                  key={row.scenario}
                  sx={{ typography: "s3", color: "text.secondary" }}
                >
                  {`${row.scenario} · ${row.reason}`}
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
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  refusal: PropTypes.string,
};
