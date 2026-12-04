import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  FormControlLabel,
  MenuItem,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { SectionCard } from "../../components/primitives";
import { compareScenarios } from "../../_mock/rlRuns";
import { PassRateChart, TextLink } from "./RlParts";
import { NUM_SX, TABLE_SX, deltaColor, pctText, ptsText } from "./rlFormat";

/* Two runs side by side: their curves overlaid, then every scenario with its
   pass rate in each and the change. */
export default function RlCompareView({ a, b, runs, onBack, onPick }) {
  const [onlyRegressed, setOnlyRegressed] = useState(false);
  const rows = useMemo(() => compareScenarios(a, b), [a, b]);
  const shown = onlyRegressed
    ? rows.filter((r) => r.delta != null && r.delta < 0)
    : rows;
  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
        <TextLink onClick={onBack} sx={{ typography: "s2", fontWeight: 400 }}>
          Training runs
        </TextLink>
        {" / "}
        <Box component="span" sx={{ color: "text.primary" }}>
          {`Compare ${a.name}`}
        </Box>
      </Typography>

      <Stack direction="row" alignItems="center" spacing={1.5}>
        <Typography sx={{ typography: "m3", fontWeight: 600, flex: 1 }}>
          {`${a.name} vs ${b.name}`}
        </Typography>
        <TextField
          select
          size="small"
          value={b.id}
          onChange={(e) => onPick(a.id, e.target.value)}
          inputProps={{ "aria-label": "Compare with" }}
          sx={{ minWidth: 200 }}
        >
          {runs
            .filter((r) => r.id !== a.id)
            .map((r) => (
              <MenuItem key={r.id} value={r.id}>
                {r.name}
              </MenuItem>
            ))}
        </TextField>
      </Stack>

      <SectionCard dense title="Pass rate over time">
        <Box sx={{ p: 1.5 }}>
          <PassRateChart
            lines={[
              { name: a.name, series: a.series },
              { name: b.name, series: b.series, dashed: true },
            ]}
          />
        </Box>
      </SectionCard>

      <Box>
        <Stack direction="row" alignItems="center" sx={{ mb: 1 }}>
          <Typography sx={{ typography: "s1", fontWeight: 600, flex: 1 }}>
            Scenarios
          </Typography>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={onlyRegressed}
                onChange={(e) => setOnlyRegressed(e.target.checked)}
              />
            }
            label={
              <Typography sx={{ typography: "s2" }}>Only regressed</Typography>
            }
          />
        </Stack>
        <Table size="small" sx={TABLE_SX}>
          <TableHead>
            <TableRow>
              <TableCell>Scenario</TableCell>
              <TableCell sx={{ textAlign: "right" }}>This run</TableCell>
              <TableCell sx={{ textAlign: "right" }}>Last run</TableCell>
              <TableCell sx={{ textAlign: "right" }}>Change</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {shown.map((r) => (
              <TableRow key={r.id}>
                <TableCell sx={{ maxWidth: 360 }}>
                  <Typography noWrap sx={{ typography: "s2" }}>
                    {r.title}
                  </Typography>
                </TableCell>
                <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                  {pctText(r.rate)}
                </TableCell>
                <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                  {pctText(r.was)}
                </TableCell>
                <TableCell sx={{ ...NUM_SX, color: deltaColor(r.delta) }}>
                  {ptsText(r.delta) || "—"}
                </TableCell>
              </TableRow>
            ))}
            {!shown.length && (
              <TableRow>
                <TableCell
                  colSpan={4}
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  No scenario got worse.
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </Box>
    </Stack>
  );
}
RlCompareView.propTypes = {
  a: PropTypes.object.isRequired,
  b: PropTypes.object.isRequired,
  runs: PropTypes.array.isRequired,
  onBack: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
};
