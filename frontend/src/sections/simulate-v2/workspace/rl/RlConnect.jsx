import PropTypes from "prop-types";
import { useState } from "react";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import { paths } from "src/routes/paths";
import {
  RL_REFUSALS,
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
import { CopyButton, KvRows, TextLink } from "./RlParts";
import { plural } from "./rlFormat";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/*
  Connect your trainer: the key, then the one command, then the facts a
  trainer may need (endpoint, way in, tool format, cost). The standard way
  in (your agent drives) is the default; the hosted way is one link below
  the command, not a choice to make first.
*/
export default function RlConnect({ env, envState, patch, runs, onOpenGuide }) {
  const ways = rlWaysOf(env, envState);
  const [picked, setPicked] = useState(null);
  const drive = ways.find((w) => w.id === picked && w.enabled)
    ? picked
    : firstWayOf(ways);
  const way = ways.find((w) => w.id === drive);
  const other = ways.find((w) => w.id !== drive);
  const [checked, setChecked] = useState(null);
  const key = activeKeyOf(envState);
  const live = key && !key.revokedAt;
  const endpoint = rlEndpointOf(env);
  const command = rlCommandOf(
    drive,
    env,
    nextRunNameOf(runs, way.way, rlAgentNameOf(env, envState)),
  );
  const fit = driveFitOf(env, envState);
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
          {key ? key.masked : "No key yet"}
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
            <TextLink
              onClick={() => {
                patch(revokeKeyPatch(envState, key.id));
                setChecked(null);
              }}
              sx={{
                ml: 1.5,
                typography: "s3",
                fontWeight: 400,
                color: "text.tertiary",
              }}
            >
              Revoke
            </TextLink>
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
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={() => {
              patch(rlKeyPatch(envState, "train"));
              setChecked(null);
            }}
            startIcon={
              <Iconify icon="solar:key-minimalistic-linear" width={14} />
            }
          >
            Create key
          </Button>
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
          <Stack
            direction="row"
            spacing={1}
            alignItems="baseline"
            sx={{ mt: 0.75 }}
          >
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {way.label}
            </Typography>
            {other &&
              (other.enabled ? (
                <TextLink
                  onClick={() => setPicked(other.id)}
                  sx={{ typography: "s3", fontWeight: 400 }}
                >
                  {`Or: ${other.label.toLowerCase()}`}
                </TextLink>
              ) : (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {`· ${other.label}: ${other.reason.toLowerCase()}`}
                </Typography>
              ))}
          </Stack>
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
                    sx={{ minWidth: 180, "& .MuiInputBase-input": { py: 0.5 } }}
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
                  <>
                    {`≈ ${cost.credits.toLocaleString()} credits per run`}
                    <Box component="span" sx={{ color: "text.tertiary" }}>
                      {` · ${cost.tasks} tasks × ${cost.perTask} attempts × ${cost.each}`}
                    </Box>
                  </>
                ),
                action: onOpenGuide ? (
                  <TextLink onClick={onOpenGuide}>Read the guide</TextLink>
                ) : null,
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
};
