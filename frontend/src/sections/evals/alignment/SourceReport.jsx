import React, { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Box,
  ButtonBase,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import {
  cellRows,
  headlineOf,
  kappaStrengthLabel,
  kappaText,
  openRowsHref,
  pctText,
  targetLine,
} from "./agreementModel";

const tabular = { fontVariantNumeric: "tabular-nums" };

/**
 * k×k matrix, laid out like the Dataset Summary's Judge vs human: rows =
 * the judge's verdict, columns = the reviewers'. Each cell opens its rows.
 */
function Matrix({ report, source, pairs }) {
  const theme = useTheme();
  const navigate = useNavigate();
  const labels = report.labels ?? [];
  return (
    <Box
      data-testid="w7-agreement-matrix"
      sx={{
        display: "grid",
        gridTemplateColumns: `120px repeat(${labels.length}, minmax(84px, 1fr))`,
        gap: 0.75,
        alignItems: "center",
        maxWidth: 140 + labels.length * 120,
      }}
    >
      <span />
      {labels.map((l) => (
        <Typography
          key={l}
          typography="s3"
          color="text.secondary"
          align="center"
        >
          Reviewers {l}
        </Typography>
      ))}
      {labels.map((jl, j) => (
        <React.Fragment key={jl}>
          <Typography typography="s3" color="text.secondary">
            Judge {jl}
          </Typography>
          {labels.map((hl, h) => {
            const count = report.matrix?.[h]?.[j] ?? 0;
            const agree = h === j;
            const statusRole = agree
              ? theme.palette.status?.success
              : theme.palette.status?.danger;
            const tone =
              statusRole?.solid ??
              (agree ? theme.palette.success.main : theme.palette.error.main);
            const cellBg = statusRole?.bg ?? alpha(tone, agree ? 0.14 : 0.1);
            const ids = cellRows(pairs, labels, h, j);
            const href = openRowsHref(
              source,
              ids,
              agree ? `judge ${jl} · reviewers ${hl}` : "judge ≠ reviewers",
            );
            return (
              <ButtonBase
                key={hl}
                disabled={!count || !href}
                onClick={() => href && navigate(href)}
                data-testid={`w7-cell-${hl}-${jl}`}
                aria-label={`${count} rows: judge ${jl}, reviewers ${hl}`}
                sx={{
                  height: 56,
                  borderRadius: 1,
                  flexDirection: "column",
                  bgcolor: cellBg,
                  border: "1px solid",
                  borderColor: alpha(tone, 0.35),
                  "&:hover": { bgcolor: alpha(tone, agree ? 0.2 : 0.16) },
                  "&.Mui-disabled": { opacity: 0.6 },
                }}
              >
                <Typography typography="m3" fontWeight={600} sx={tabular}>
                  {count}
                </Typography>
                <Typography typography="s3" color="text.secondary">
                  {agree ? "Agree" : "Disagree"}
                </Typography>
              </ButtonBase>
            );
          })}
        </React.Fragment>
      ))}
    </Box>
  );
}

Matrix.propTypes = {
  report: PropTypes.object.isRequired,
  source: PropTypes.object,
  pairs: PropTypes.array,
};

/** The selected source: headline, matrix, per-label table, target. */
const SourceReport = ({ report, pairs }) => {
  const [target, setTarget] = useState("");
  const source = report.source;
  if (report.numeric)
    return (
      <Section variant="panel" title="Agreement summary">
        <Typography typography="s1" data-testid="w7-numeric-headline">
          Spearman ρ {kappaText(report.spearman)} · mean absolute difference{" "}
          {kappaText(report.mad)} · n {report.n}
        </Typography>
      </Section>
    );
  const line = targetLine(report.accuracy, target);
  const kappaTier = kappaStrengthLabel(report.kappa);
  const exactAgreed =
    report.accuracy != null && report.n != null
      ? Math.round(Number(report.accuracy) * Number(report.n))
      : null;
  const kappaRole =
    Number(report.kappa) >= 0.61
      ? "success"
      : Number(report.kappa) >= 0.41
        ? "info"
        : "warning";
  return (
    <Section
      variant="panel"
      title={
        <Stack direction="row" gap={1.5} alignItems="center" flexWrap="wrap">
          <Typography
            component="span"
            typography="m3"
            fontWeight={600}
            sx={tabular}
            data-testid="w7-headline"
          >
            {headlineOf(report)}
          </Typography>
          {kappaTier ? (
            <StatusBadge
              role={kappaRole}
              label={
                exactAgreed != null
                  ? `${kappaTier} (κ) · ${exactAgreed}/${report.n} exact match`
                  : `${kappaTier} (κ)`
              }
              data-testid="w7-kappa-strength"
            />
          ) : null}
        </Stack>
      }
      actions={
        <Stack direction="row" gap={1} alignItems="center">
          <Typography typography="s2" color="text.secondary">
            Target agreement
          </Typography>
          <TextField
            size="small"
            type="number"
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            inputProps={{
              min: 1,
              max: 100,
              "aria-label": "Target agreement %",
              "data-testid": "w7-target",
            }}
            sx={{ width: 80 }}
          />
          <Typography typography="s2" color="text.secondary">
            %
          </Typography>
          {line ? (
            <Typography
              typography="s2"
              fontWeight={600}
              color={line === "Reached" ? "success.main" : "warning.dark"}
              data-testid="w7-target-line"
            >
              {line}
            </Typography>
          ) : null}
        </Stack>
      }
    >
      <Stack direction={{ xs: "column", md: "row" }} gap={3}>
        <Matrix report={report} source={source} pairs={pairs} />
        <Box sx={{ flex: 1, minWidth: 0, overflowX: "auto" }}>
          <Table
            size="small"
            data-testid="w7-per-label"
            sx={{ "& td, & th": { typography: "s2", borderColor: "divider" } }}
          >
            <TableHead>
              <TableRow sx={{ bgcolor: "background.subtle" }}>
                {["Label", "Precision", "Recall", "F1", "Reviewer rows"].map(
                  (h, i) => (
                    <TableCell
                      key={h}
                      align={i ? "right" : "left"}
                      sx={{ fontWeight: 500, color: "text.secondary" }}
                    >
                      {h}
                    </TableCell>
                  ),
                )}
              </TableRow>
            </TableHead>
            <TableBody>
              {(report.per_label ?? []).map((l) => (
                <TableRow key={l.label} hover>
                  <TableCell>{l.label}</TableCell>
                  <TableCell align="right" sx={tabular}>
                    {pctText(l.precision)}
                  </TableCell>
                  <TableCell align="right" sx={tabular}>
                    {pctText(l.recall)}
                  </TableCell>
                  <TableCell align="right" sx={tabular}>
                    {kappaText(l.f1)}
                  </TableCell>
                  <TableCell align="right" sx={tabular}>
                    {l.support}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{ mt: 1.5 }}
            data-testid="w7-stored-note"
          >
            Stored verdicts, as the judge wrote them.{" "}
            {report.stored_vs_rescored == null
              ? "No rescore comparison is available."
              : `Reported rescore comparison: ${report.stored_vs_rescored} of ${report.n} verdicts differ.`}
          </Typography>
        </Box>
      </Stack>
    </Section>
  );
};

SourceReport.propTypes = {
  report: PropTypes.object.isRequired,
  pairs: PropTypes.array,
};

export default SourceReport;
