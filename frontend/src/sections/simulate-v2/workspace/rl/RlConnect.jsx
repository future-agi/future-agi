import PropTypes from "prop-types";
import { useState } from "react";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import { paths } from "src/routes/paths";
import {
  RL_ISOLATION,
  RL_REFUSALS,
  RL_SCALE,
  TOOL_FORMATS,
  activeKeyOf,
  isBrowserRlEnv,
  isToolFormat,
  revokeKeyPatch,
  rlKeyPatch,
} from "../../_mock/release";
import {
  costEstimateOf,
  keyCheckOf,
  nextRunNameOf,
  rlCommandOf,
  rlEndpointOf,
} from "../../_mock/rlRuns";
import { rlAgentNameOf } from "../../_mock/rlBrowser";
import { driveFitOf, firstWayOf, rlWaysOf } from "../../_mock/rlWays";
import { RlRefusal } from "../RlAccessParts";
import { RlStepSheet } from "./RlBrowserParts";
import { RlNewKeyDialog, RlSendToEngineerDialog } from "./RlKeyDialogs";
import { CopyButton, Gate, KvRows, TextLink } from "./RlParts";
import { permReasonsOf, plural } from "./rlFormat";
import RlCostLine from "./RlCostLine";
import { useRoleGates } from "../../_mock/previewRole";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/*
  Connect your trainer: the key, then the one command, then the facts a
  trainer may need (endpoint, way in, tool format, cost). The standard way
  in (my agent runs on my side) is the default; the hosted way is one link below
  the command, not a choice to make first.
*/
export default function RlConnect({
  env,
  envState,
  patch,
  runs,
  onOpenGuide,
  onKeyCreated,
}) {
  const ways = rlWaysOf(env, envState);
  const perm = permReasonsOf(useRoleGates());
  const [picked, setPicked] = useState(null);
  const drive = ways.find((w) => w.id === picked && w.enabled)
    ? picked
    : firstWayOf(ways);
  const way = ways.find((w) => w.id === drive);
  const other = ways.find((w) => w.id !== drive);
  const [checked, setChecked] = useState(null);
  const key = activeKeyOf(envState);
  const live = key && !key.revokedAt;
  /* The key just made, in full: shown once in a popup and filled into the
     command while this page is open. Only the masked form is stored. */
  const [revealed, setRevealed] = useState(null);
  const [dialog, setDialog] = useState(null);
  const shownKey = live && revealed?.id === key.id ? revealed : null;
  const endpoint = rlEndpointOf(env);
  const baseCommand = rlCommandOf(
    drive,
    env,
    nextRunNameOf(runs, way.way, rlAgentNameOf(env, envState)),
  );
  const keyLine = (api, secret) =>
    `export FI_API_KEY=${api} FI_SECRET_KEY=${secret}   # RL trainer key`;
  /* With the new key in hand the command is ready to paste as it is. */
  const command = !shownKey
    ? baseCommand
    : baseCommand.includes("FI_API_KEY=…")
      ? baseCommand.replace(
          /export FI_API_KEY=… FI_SECRET_KEY=….*$/m,
          keyLine(shownKey.api, shownKey.secret),
        )
      : `${keyLine(shownKey.api, shownKey.secret)}\n${baseCommand}`;
  const createKey = () => {
    const rand = (n) =>
      Array.from({ length: n }, () =>
        "abcdefghijklmnopqrstuvwxyz0123456789".charAt(
          Math.floor(Math.random() * 36),
        ),
      ).join("");
    const api = `fi_rl_${rand(24)}`;
    const secret = `fi_sk_${rand(32)}`;
    const p = rlKeyPatch(envState, "train", api.slice(-4));
    patch(p);
    setRevealed({ id: p.rlKeys[0].id, api, secret });
    setChecked(null);
    setDialog("key");
    onKeyCreated?.();
  };
  const fit = driveFitOf(env, envState);
  const running = runs.filter((r) => r.status === "Running").length;
  const used = runs.reduce((n, r) => n + r.credits, 0);
  const cost = costEstimateOf(envState);
  /* ?rl=capacity or ?rl=credits shows a refused session; ?rl_format=x is unknown. */
  const [params] = useSearchParams();
  const refusal = RL_REFUSALS[params.get("rl")] || null;
  const format = envState.rlToolFormat || params.get("rl_format") || "ors";
  const badFormat = !isToolFormat(format);

  const keyRow = (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ px: 1.5, minHeight: 44 }}
    >
      <Typography sx={{ typography: "s2", color: "text.tertiary", width: 120 }}>
        Trainer key
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          sx={{ typography: "s2", fontFamily: live ? "monospace" : undefined }}
        >
          {key ? key.masked : ""}
          {key?.revokedAt && (
            <Box
              component="span"
              sx={{ ml: 1, color: "status.danger.fg", fontFamily: "inherit" }}
            >
              Revoked
            </Box>
          )}
          {key && (
            <Box
              component={RouterLink}
              to={paths.dashboard.settings.developer}
              sx={{
                ml: 1.5,
                typography: "s3",
                color: "text.tertiary",
                textDecoration: "underline",
              }}
            >
              All keys
            </Box>
          )}
          {live && patch && (
            <Gate reason={perm.revoke}>
              <TextLink
                disabled={!!perm.revoke}
                onClick={() => {
                  patch(revokeKeyPatch(envState, key.id));
                  setChecked(null);
                  setRevealed(null);
                }}
                sx={{
                  ml: 1.5,
                  typography: "s3",
                  fontWeight: 400,
                  color: perm.revoke ? "text.disabled" : "text.tertiary",
                }}
              >
                Revoke
              </TextLink>
            </Gate>
          )}
        </Typography>
        {checked && (
          <Typography
            sx={{
              typography: "s3",
              color: checked.ok ? "status.success.fg" : "status.danger.fg",
            }}
          >
            {checked.ok
              ? `Works · ${checked.split} split · ${plural(checked.tasks, "task")}`
              : "Revoked · create a new key"}
          </Typography>
        )}
      </Box>
      <Button
        size="small"
        variant="outlined"
        onClick={() => setDialog("engineer")}
        startIcon={<Iconify icon="solar:letter-linear" width={14} />}
        sx={OUTLINE}
      >
        Send to your engineer
      </Button>
      {live ? (
        <Button
          size="small"
          variant="outlined"
          onClick={() => setChecked(keyCheckOf(envState))}
          sx={OUTLINE}
        >
          Check key
        </Button>
      ) : (
        patch && (
          <Gate reason={perm.key}>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!!perm.key}
              onClick={createKey}
              startIcon={
                <Iconify icon="solar:key-minimalistic-linear" width={14} />
              }
            >
              Create key
            </Button>
          </Gate>
        )
      )}
    </Stack>
  );

  return (
    <Stack spacing={1.5}>
      <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
        {keyRow}
        <Box sx={{ px: 1.5, pb: 1.5 }}>
          <RlRefusal refusal={refusal} />
          <CodeBlock code={command} />
          {/* Where the command goes, and whether the key is in it. */}
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
          >
            {shownKey
              ? "Paste in a terminal where your trainer runs · your key is filled in"
              : live
                ? "Paste in a terminal where your trainer runs · put your key where it says …"
                : "Paste in a terminal where your trainer runs · create a key first"}
          </Typography>
        </Box>
        <Box sx={{ borderTop: 1, borderColor: "divider" }}>
          <KvRows
            rows={[
              {
                k: "Endpoint",
                v: (
                  <Typography
                    noWrap
                    sx={{ typography: "s2", fontFamily: "monospace" }}
                  >
                    {endpoint}
                  </Typography>
                ),
                action: <CopyButton value={endpoint} label="Copy endpoint" />,
              },
              {
                k: "Way in",
                v: (
                  <>
                    {way.label}
                    {other &&
                      (other.enabled ? (
                        <TextLink
                          onClick={() => setPicked(other.id)}
                          sx={{ ml: 1, typography: "s2", fontWeight: 400 }}
                        >
                          {`Or: ${other.label}`}
                        </TextLink>
                      ) : (
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {` · ${other.label}: ${other.reason.toLowerCase()}`}
                        </Box>
                      ))}
                  </>
                ),
              },
              ...(drive === "whole_agent" && fit.refused > 0
                ? [
                    {
                      k: "Tasks",
                      v: (
                        <>
                          {`${fit.runnable} of ${fit.total} run this way`}
                          <Box component="span" sx={{ color: "text.tertiary" }}>
                            {" · the rest have simulated actors"}
                          </Box>
                        </>
                      ),
                    },
                  ]
                : []),
              {
                k: "Run and round",
                v: (
                  <Box sx={{ py: 0.5 }}>
                    <Typography sx={{ typography: "s2" }}>
                      Tag each attempt with run and round; that draws the
                      learning curve
                    </Typography>
                    {[
                      ["SDK", `run="<name>", step=<round>`],
                      ["HTTP", "X-Training-Run / X-Training-Step headers"],
                    ].map(([k, v]) => (
                      <Typography
                        key={k}
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        {`${k} · `}
                        <Box component="span" sx={{ fontFamily: "monospace" }}>
                          {v}
                        </Box>
                      </Typography>
                    ))}
                  </Box>
                ),
              },
              {
                k: "Tool format",
                v: (
                  <TextField
                    select
                    size="small"
                    value={format}
                    error={badFormat}
                    disabled={!patch}
                    onChange={(e) => patch?.({ rlToolFormat: e.target.value })}
                    inputProps={{ "aria-label": "Tool format" }}
                    SelectProps={{
                      renderValue: (v) =>
                        TOOL_FORMATS.find((f) => f.id === v)?.label || v,
                    }}
                    sx={{
                      minWidth: 160,
                      "& .MuiInputBase-root": { height: 28, typography: "s2" },
                      "& .MuiInputBase-input": { py: 0 },
                    }}
                  >
                    {badFormat && (
                      <MenuItem value={format} disabled>
                        {format}
                      </MenuItem>
                    )}
                    {TOOL_FORMATS.map((f) => (
                      <MenuItem key={f.id} value={f.id}>
                        {f.label}
                      </MenuItem>
                    ))}
                  </TextField>
                ),
              },
              {
                k: "Cost",
                v: (
                  <RlCostLine
                    envState={envState}
                    patch={patch}
                    disabled={!!perm.key}
                    tasks={
                      drive === "whole_agent" && fit.refused > 0
                        ? fit.runnable
                        : undefined
                    }
                  />
                ),
                action: onOpenGuide ? (
                  <TextLink onClick={onOpenGuide}>Read the guide</TextLink>
                ) : null,
              },
              {
                k: "Limits",
                v: (
                  <>
                    {`${RL_SCALE.limit} sessions at once per organisation`}
                    {running > 0 && ` · ${running} running`}
                    {runs.length > 0 &&
                      ` · ${used.toLocaleString()} credits used`}
                    <Tooltip arrow title={RL_ISOLATION}>
                      <Box
                        component="span"
                        sx={{
                          color: "status.success.fg",
                          ml: 1,
                          cursor: "help",
                        }}
                      >
                        · Isolated
                      </Box>
                    </Tooltip>
                    <Box
                      component="span"
                      sx={{
                        display: "block",
                        typography: "s3",
                        color: "text.tertiary",
                      }}
                    >
                      {`Each session: starts within ${RL_SCALE.startMin} min · ends after ${RL_SCALE.idleMin} idle min or ${RL_SCALE.maxHours} h · ${RL_SCALE.requestMb} MB per request`}
                    </Box>
                  </>
                ),
              },
            ]}
          />
          {badFormat && (
            <Typography
              sx={{
                typography: "s3",
                color: "status.danger.fg",
                px: 1.5,
                pb: 1,
              }}
            >
              {`Unknown format "${format}". Use ORS, OpenAI tools, Anthropic tools or MCP.`}
            </Typography>
          )}
        </Box>
      </Box>
      {isBrowserRlEnv(env) && <RlStepSheet env={env} envState={envState} />}
      {dialog === "key" && shownKey && (
        <RlNewKeyDialog
          apiKey={shownKey.api}
          secretKey={shownKey.secret}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog === "engineer" && (
        <RlSendToEngineerDialog
          message={[
            `Can you connect our trainer to the "${env.name}" RL environment on Future AGI?`,
            "",
            `1. Open ${typeof window !== "undefined" ? window.location.origin : ""}${paths.dashboard.simulate.environmentStep(env.id, "rl-training")}`,
            "2. Create a trainer key there (it is shown once).",
            "3. In a terminal where the trainer runs, with the key in place of …:",
            "",
            baseCommand,
            "",
            `Endpoint: ${endpoint}`,
            `Way in: ${way.label} · tool format ${TOOL_FORMATS.find((f) => f.id === format)?.label || format}`,
            `Tasks: ${cost.tasks} to train on · ≈ ${cost.credits.toLocaleString()} credits per run`,
          ].join("\n")}
          onClose={() => setDialog(null)}
        />
      )}
    </Stack>
  );
}
RlConnect.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no key changes. */
  patch: PropTypes.func,
  runs: PropTypes.array.isRequired,
  onOpenGuide: PropTypes.func,
  /* Called after a new key is made (the setup box stays open). */
  onKeyCreated: PropTypes.func,
};
