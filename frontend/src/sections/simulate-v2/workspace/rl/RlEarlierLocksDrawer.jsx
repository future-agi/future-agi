import PropTypes from "prop-types";
import { useMemo } from "react";
import {
  Box,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { earlierLockRunsOf } from "../../_mock/rlEarlierLocks";
import { dateText } from "./rlFormat";
import RlHeldOutCell from "./RlHeldOutCell";
import { RlRunName, RlRunStatus, RlScore } from "./RlRunsTable";
import {
  RL_HELP_COPY,
  RL_NUM_SX,
  RL_RUNS_COPY,
  RL_TABLE_SX,
  RUN_NAME_CELL_SX,
} from "./rlCopy";

const COPY = RL_HELP_COPY.locks;
const COLS = RL_RUNS_COPY.columns;

/* Earlier locks keep their scores: each one's runs and test scores, read-only. */
export default function RlEarlierLocksDrawer({ open, onClose, env, envState }) {
  const locks = useMemo(
    () => (open ? earlierLockRunsOf(env, envState) : []),
    [open, env, envState],
  );
  return (
    <SideDrawer open={open} onClose={onClose} width={640}>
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
              {COPY.title}
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {COPY.subtitle}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Stack>
        <Stack
          spacing={3}
          sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
        >
          {locks.map((l) => (
            <Box key={`${l.version}-${l.at}`}>
              <Typography sx={{ typography: "s1", fontWeight: 600, mb: 0.5 }}>
                {`${envLabelOf(env, envState, l.version)} · ${dateText(l.at)} – ${dateText(l.unlockedAt)}`}
              </Typography>
              {l.runs.length ? (
                <Table size="small" sx={RL_TABLE_SX}>
                  <TableHead>
                    <TableRow>
                      <TableCell sx={RUN_NAME_CELL_SX}>{COLS.run}</TableCell>
                      <TableCell sx={RL_NUM_SX}>{COLS.attempts}</TableCell>
                      <TableCell sx={RL_NUM_SX}>{COLS.training}</TableCell>
                      <TableCell>{COLS.heldOut}</TableCell>
                      <TableCell sx={{ width: 90 }}>{COLS.status}</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {l.runs.map((r) => (
                      <TableRow key={r.id}>
                        <TableCell sx={RUN_NAME_CELL_SX}>
                          <RlRunName
                            name={r.name}
                            detail={RL_RUNS_COPY.kinds[r.way]}
                          />
                        </TableCell>
                        <TableCell sx={RL_NUM_SX}>
                          {r.attemptCount.toLocaleString()}
                        </TableCell>
                        <TableCell sx={RL_NUM_SX}>
                          <RlScore
                            rate={r.passRate}
                            passed={r.passed}
                            scored={r.scored}
                          />
                        </TableCell>
                        <TableCell>
                          <RlHeldOutCell
                            run={r}
                            test={l.tests.find((x) => x.run.id === r.id)}
                          />
                        </TableCell>
                        <TableCell>
                          <RlRunStatus status={r.status} />
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              ) : (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {COPY.noRuns}
                </Typography>
              )}
            </Box>
          ))}
        </Stack>
      </Box>
    </SideDrawer>
  );
}
RlEarlierLocksDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
};
