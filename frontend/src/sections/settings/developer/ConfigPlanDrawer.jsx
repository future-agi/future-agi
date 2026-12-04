import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/sections/simulate-v2/components/SideDrawer";
import {
  OP_LABEL,
  PARTIAL_OF,
  PROFILES,
  SAMPLE_PLAN,
  SAMPLE_PROMOTE,
  STALE_TEXT,
  COUNTS_OF,
} from "./configPlan";

/*
  Review a settings plan before it's applied (T38): the workspace it targets
  by profile, every change as a diff, and what each change can and can't be
  rolled back to. A change that can't be undone needs its own tick. Nothing
  here deploys the agent.
*/
const OP_COLOR = {
  add: "status.success.fg",
  change: "text.secondary",
  remove: "status.danger.fg",
};

export default function ConfigPlanDrawer({
  open,
  onClose,
  mode = "apply",
  state = "normal",
  onDone,
}) {
  const promote = mode === "promote";
  const plan = promote ? SAMPLE_PROMOTE : SAMPLE_PLAN;
  const [ack, setAck] = useState(false);
  const [typed, setTyped] = useState("");
  const [done, setDone] = useState(false);
  const [failed, setFailed] = useState(null);
  const stale = state === "stale";
  const risky = plan.changes.some((c) => c.danger);
  const target = promote ? plan.to : plan.profile;
  const cell = {
    typography: "s2",
    py: 0.875,
    px: 1,
    borderBottom: 1,
    borderColor: "divider",
    verticalAlign: "top",
  };
  const needsTyped = promote;
  const ready =
    !stale &&
    !done &&
    !failed &&
    (needsTyped ? typed.trim() === plan.to : !risky || ack);
  const run = () => {
    if (state === "partial") {
      setFailed(PARTIAL_OF(plan));
      return;
    }
    setDone(true);
    onDone?.({
      id: "ch-1043",
      profile: target,
      kind: promote ? "Promote" : "Apply",
      summary: promote
        ? `${plan.changes.length} changes from ${plan.from}`
        : `Plan ${plan.id} · ${plan.changes.length} changes`,
      by: "You",
      at: "Just now",
      rollback: !risky,
    });
  };
  return (
    <SideDrawer open={open} onClose={onClose} width={760}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              {promote
                ? "Promote staging → production"
                : `Plan ${plan.id} · profile ${plan.profile}`}
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {promote
                ? `Settings that differ · from ${plan.file}`
                : `${PROFILES[plan.profile].workspace} · from ${plan.file}`}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Stack
          spacing={2}
          sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
        >
          {stale && (
            <Alert severity="warning" sx={{ typography: "s2" }}>
              {STALE_TEXT}
            </Alert>
          )}

          {failed && (
            <Alert severity="error" sx={{ typography: "s2" }}>
              {`${failed.done} of ${failed.total} applied · ${failed.reason}`}
            </Alert>
          )}

          <Stack direction="row" spacing={2}>
            {COUNTS_OF(plan).map(({ op, n }) => (
              <Typography
                key={op}
                sx={{
                  typography: "s2",
                  fontWeight: 600,
                  color: n ? OP_COLOR[op] : "text.disabled",
                }}
              >
                {OP_LABEL[op].charAt(0)}
                {n}
              </Typography>
            ))}
          </Stack>

          <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
            <Box component="thead">
              <Box component="tr">
                {["", "Setting", "Change", "Undo"].map((h) => (
                  <Box
                    component="th"
                    key={h || "op"}
                    sx={{
                      ...cell,
                      typography: "s3",
                      color: "text.tertiary",
                      fontWeight: 500,
                      textAlign: "left",
                    }}
                  >
                    {h}
                  </Box>
                ))}
              </Box>
            </Box>
            <Box component="tbody">
              {plan.changes.map((c) => (
                <Box component="tr" key={c.path}>
                  <Box
                    component="td"
                    sx={{ ...cell, color: OP_COLOR[c.op], width: 70 }}
                  >
                    {OP_LABEL[c.op]}
                  </Box>
                  <Box
                    component="td"
                    sx={{
                      ...cell,
                      fontFamily: "ui-monospace, Menlo, monospace",
                      width: 210,
                    }}
                  >
                    {c.path}
                  </Box>
                  <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                    {c.what}
                  </Box>
                  <Box
                    component="td"
                    sx={{
                      ...cell,
                      color: c.danger ? "status.danger.fg" : "text.secondary",
                    }}
                  >
                    <Tooltip title={c.note || ""} placement="top">
                      <span>{c.rollback}</span>
                    </Tooltip>
                  </Box>
                </Box>
              ))}
            </Box>
          </Box>

          {risky && !promote && (
            <FormControlLabel
              sx={{ "& .MuiFormControlLabel-label": { typography: "s2" } }}
              control={
                <Checkbox
                  size="small"
                  checked={ack}
                  onChange={(e) => setAck(e.target.checked)}
                />
              }
              label="I understand one change is irreversible"
            />
          )}
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            pl: 2.5,
            pr: 9,
            py: 1.5,
            borderTop: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          {promote && !done ? (
            <TextField
              size="small"
              value={typed}
              disabled={stale || !!failed}
              onChange={(e) => setTyped(e.target.value)}
              placeholder='Type "production" to confirm'
              sx={{ flex: 1 }}
            />
          ) : (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
            >
              {done
                ? promote
                  ? "Promoted · roll back from Recent changes"
                  : "Applied to staging"
                : `fi config apply --profile ${plan.profile} --plan ${plan.id}`}
            </Typography>
          )}
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!ready}
            onClick={run}
          >
            {done
              ? promote
                ? "Promoted"
                : "Applied"
              : promote
                ? "Promote to production"
                : "Apply to staging"}
          </Button>
        </Stack>
      </Box>
    </SideDrawer>
  );
}
ConfigPlanDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  /* apply: review a plan · promote: staging → production */
  mode: PropTypes.oneOf(["apply", "promote"]),
  /* normal · stale · partial — the demo states */
  state: PropTypes.oneOf(["normal", "stale", "partial"]),
  onDone: PropTypes.func,
};
