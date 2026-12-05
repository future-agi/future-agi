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
import { RL_WAYS } from "../../_mock/rlRuns";
import { earlierLockRunsOf } from "../../_mock/rlEarlierLocks";
import { CELL_SX, NUM_SX, TABLE_SX, dateText, pctText } from "./rlFormat";

const VERDICT = {
  better: "Better",
  worse: "Worse",
  same: "No change",
  close: "Too close to call",
  first: "First score",
};

/* Earlier locks keep their scores: each one's runs and test scores, read-only. */
export default function RlEarlierLocksDrawer({ open, onClose, env, envState }) {
  const locks = useMemo(
    () => (open ? earlierLockRunsOf(env, envState) : []),
    [open, env, envState],
  );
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
              Earlier locks
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              Their runs stopped at unlock. Scores stay.
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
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
                <Table size="small" sx={TABLE_SX}>
                  <TableHead>
                    <TableRow>
                      <TableCell>Run</TableCell>
                      <TableCell>Way in</TableCell>
                      <TableCell sx={{ textAlign: "right" }}>
                        Attempts
                      </TableCell>
                      <TableCell sx={{ textAlign: "right" }}>
                        Pass rate
                      </TableCell>
                      <TableCell sx={{ textAlign: "right" }}>Test</TableCell>
                      <TableCell>Result</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {l.runs.map((r) => {
                      const t = l.tests.find((x) => x.run.id === r.id);
                      return (
                        <TableRow key={r.id}>
                          <TableCell
                            sx={{
                              ...CELL_SX,
                              color: "text.primary",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {r.name}
                          </TableCell>
                          <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                            {RL_WAYS[r.way]}
                          </TableCell>
                          <TableCell
                            sx={{ ...NUM_SX, color: "text.secondary" }}
                          >
                            {r.attemptCount.toLocaleString()}
                          </TableCell>
                          <TableCell
                            sx={{ ...NUM_SX, color: "text.secondary" }}
                          >
                            {pctText(r.passRate)}
                          </TableCell>
                          <TableCell
                            sx={{ ...NUM_SX, color: "text.secondary" }}
                          >
                            {t?.result ? pctText(t.result.rate) : "—"}
                          </TableCell>
                          <TableCell sx={CELL_SX}>
                            {r.status === "Cancelled"
                              ? "Stopped at unlock"
                              : VERDICT[t?.verdict] || "Not scored on test"}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              ) : (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  No runs on this lock.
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
