import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import { RL_SCALE, rewardLabelOf, sessionStatusOf } from "../_mock/release";

/*
  The pieces the RL access panel is made of, shared by an environment's RL
  access tab and a catalogue world's, so both read the same: reward line,
  workspace API key row, refusal banner and the sessions table.
*/

/* The reward is fixed by the locked release — read-only text, not a picker. */
export function RlRewardLine({ reward, release, host }) {
  if (host) return null;
  return (
    <Stack spacing={0.25}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {`Reward ${rewardLabelOf(reward)} · release ${release}. Reward: 1 if the scenario passes, 0 if it fails.`}
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        <Box component="span" sx={{ color: "status.success.fg" }}>
          {`Reward ${rewardLabelOf(reward)} checked`}
        </Box>
        {" — repeating an action earns nothing more (negative control passed)."}
      </Typography>
    </Stack>
  );
}
RlRewardLine.propTypes = {
  reward: PropTypes.string,
  release: PropTypes.string,
  host: PropTypes.any,
};

/* Workspace API keys (Settings → Developer → Keys). Create key adds one; it never replaces. */
export function RlKeyRow({ created, onCreate, disabled }) {
  const { data } = useQuery({
    queryKey: ["rl-workspace-keys"],
    queryFn: () =>
      axios.get(endpoints.keys.getKeys, {
        params: { current_page_index: 0, page_size: 20 },
      }),
    select: (d) =>
      (d.data?.result?.table || [])
        .filter((r) => r.enabled !== false)
        .map((r) => ({ id: r.id, name: r.key_name, masked: r.api_key })),
  });
  const keys = [
    ...created.map((k) => ({
      id: k.id,
      name: "RL trainer key",
      masked: k.masked,
    })),
    ...(data || []),
  ];
  const [picked, setPicked] = useState("");
  const value = keys.some((k) => k.id === picked) ? picked : keys[0]?.id || "";
  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={1.5} alignItems="center">
        <Typography
          sx={{ typography: "s2", color: "text.secondary", width: 72 }}
        >
          API key
        </Typography>
        <TextField
          select
          size="small"
          value={value}
          onChange={(e) => setPicked(e.target.value)}
          inputProps={{ "aria-label": "API key" }}
          SelectProps={{
            displayEmpty: true,
            renderValue: (v) => {
              const k = keys.find((x) => x.id === v);
              return k ? `${k.name} · ${k.masked}` : "No workspace keys yet";
            },
          }}
          sx={{ flex: 1, minWidth: 0 }}
        >
          {keys.map((k) => (
            <MenuItem key={k.id} value={k.id}>
              {`${k.name} · ${k.masked}`}
            </MenuItem>
          ))}
        </TextField>
        <Button
          size="small"
          variant="outlined"
          disabled={disabled}
          onClick={() => {
            const k = onCreate();
            if (k) setPicked(k.id);
          }}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          Create key
        </Button>
      </Stack>
      <Typography sx={{ typography: "s3", color: "text.tertiary", pl: "88px" }}>
        {
          "Each trainer can have its own key. Revoking a key ends its running sessions as Cancelled · Not scored. "
        }
        <Box
          component={RouterLink}
          to={paths.dashboard.settings.developer}
          sx={{ color: "text.primary", textDecoration: "underline" }}
        >
          Manage keys in Settings → Keys
        </Box>
      </Typography>
    </Stack>
  );
}
RlKeyRow.propTypes = {
  created: PropTypes.array.isRequired,
  onCreate: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

export function RlRefusal({ refusal }) {
  if (!refusal) return null;
  return (
    <Box
      role="alert"
      sx={{
        border: 1,
        borderColor: "status.danger.fg",
        borderRadius: 1,
        px: 1.5,
        py: 1,
      }}
    >
      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
        {refusal.title}
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        {refusal.todo}
      </Typography>
    </Box>
  );
}
RlRefusal.propTypes = { refusal: PropTypes.object };

/* Sessions, with the release each ran on. */
export function RlSessions({ sessions, releaseOf, onTry, tryDisabled }) {
  const cell = {
    typography: "s2",
    py: 0.75,
    px: 1,
    borderBottom: 1,
    borderColor: "divider",
  };
  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mb: 0.5 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          Sessions
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
          Opens one session to check the key works. Your trainer opens sessions
          from code.
        </Typography>
        <Button
          size="small"
          variant="outlined"
          disabled={tryDisabled}
          onClick={onTry}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          Try one task
        </Button>
      </Stack>
      {sessions.length === 0 ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          No sessions yet. They show here as a trainer opens them.
        </Typography>
      ) : (
        <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
          <Box component="thead">
            <Box component="tr">
              {[
                "Task",
                "Split",
                "Release",
                "Reward version",
                "Status",
                "Credits",
                "Final reward",
              ].map((h, i) => (
                <Box
                  component="th"
                  key={h}
                  sx={{
                    ...cell,
                    typography: "s3",
                    color: "text.tertiary",
                    fontWeight: 500,
                    textAlign: i >= 5 ? "right" : "left",
                  }}
                >
                  {h}
                </Box>
              ))}
            </Box>
          </Box>
          <Box component="tbody">
            {sessions.map((s) => (
              <Box component="tr" key={s.id}>
                <Box component="td" sx={cell}>
                  {s.task}
                </Box>
                <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                  {s.split === "test"
                    ? "Test"
                    : s.split === "validation"
                      ? "Validation"
                      : "Train"}
                </Box>
                <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                  {`release ${releaseOf(s)}`}
                </Box>
                <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                  {rewardLabelOf(s.rewardVersion)}
                </Box>
                <Box
                  component="td"
                  sx={{
                    ...cell,
                    color:
                      sessionStatusOf(s) === "Grading error"
                        ? "status.danger.fg"
                        : "text.secondary",
                  }}
                >
                  {sessionStatusOf(s)}
                </Box>
                <Box
                  component="td"
                  sx={{
                    ...cell,
                    textAlign: "right",
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {s.credits ?? RL_SCALE.creditsPerSession}
                </Box>
                <Box
                  component="td"
                  sx={{
                    ...cell,
                    textAlign: "right",
                    fontVariantNumeric: "tabular-nums",
                    color: s.reward == null ? "text.tertiary" : "text.primary",
                  }}
                >
                  {s.reward == null ? s.rewardNote || "—" : s.reward.toFixed(2)}
                </Box>
              </Box>
            ))}
          </Box>
        </Box>
      )}
    </Box>
  );
}
RlSessions.propTypes = {
  sessions: PropTypes.array.isRequired,
  releaseOf: PropTypes.func.isRequired,
  onTry: PropTypes.func.isRequired,
  tryDisabled: PropTypes.bool,
};
