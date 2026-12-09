import { useMemo } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import PageHeader from "src/components/page-header";
import { paths } from "src/routes/paths";
import { clickable, focusRing } from "../../components/clickable";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { isRlEnv } from "../../_mock/release";
import { rlOverviewRowOf } from "../../_mock/rlOverview";
import { useSimStore } from "../../store";
import { CELL_SX, NUM_SX, TABLE_SX, dateText, pctText } from "./rlFormat";

/*
  RL training under Simulate: every chat environment your trainer can train
  on, with where each one stands. A row opens that environment's RL training
  tab.
*/
export default function RlTrainingList() {
  const { state } = useSimStore();
  const navigate = useNavigate();
  const rows = useMemo(
    () =>
      (state.myEnvironments || []).filter(isRlEnv).map((env) => {
        const envState = state.byEnv[env.id];
        return {
          env,
          envState,
          ...rlOverviewRowOf(env, envState),
        };
      }),
    [state.myEnvironments, state.byEnv],
  );
  return (
    <Box sx={{ p: 2 }}>
      <PageHeader
        sx={{ mb: 1.5 }}
        title="RL training"
        description="Environments your trainer can train on."
      />
      {rows.length === 0 ? (
        <Box
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            minHeight: 96,
            display: "grid",
            placeItems: "center",
          }}
        >
          <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
            No chat environments yet
          </Typography>
        </Box>
      ) : (
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" sx={TABLE_SX}>
            <TableHead>
              <TableRow>
                <TableCell>Environment</TableCell>
                <TableCell>Lock</TableCell>
                <TableCell>Key</TableCell>
                <TableCell sx={{ textAlign: "right" }}>Runs</TableCell>
                <TableCell sx={{ textAlign: "right" }}>Running</TableCell>
                <TableCell sx={{ textAlign: "right" }}>
                  Best held-out score
                </TableCell>
                <TableCell>Next step</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((r) => (
                <TableRow
                  key={r.env.id}
                  hover
                  {...clickable(
                    () =>
                      navigate(
                        paths.dashboard.simulate.environmentStep(
                          r.env.id,
                          "rl-training",
                        ),
                      ),
                    { label: `Open training runs for ${r.env.name}` },
                  )}
                  sx={{ cursor: "pointer", ...focusRing }}
                >
                  <TableCell
                    sx={{
                      typography: "s2",
                      fontWeight: 500,
                      color: "text.primary",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {r.env.name}
                  </TableCell>
                  <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                    {r.lockedAt
                      ? `${envLabelOf(r.env, r.envState, r.lockedVersion)} · ${dateText(r.lockedAt)}`
                      : "Not locked"}
                  </TableCell>
                  <TableCell sx={CELL_SX}>
                    {r.hasKey ? "Set" : "None"}
                  </TableCell>
                  <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                    {r.runs}
                  </TableCell>
                  <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                    {r.running}
                  </TableCell>
                  <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                    {pctText(r.best)}
                  </TableCell>
                  <TableCell
                    sx={{
                      ...CELL_SX,
                      color: "text.primary",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {r.next}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
    </Box>
  );
}
