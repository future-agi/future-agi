import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import { agoText, openRowsHref } from "./agreementModel";

const cellSx = { verticalAlign: "top" };

/** Rows where the judge and the reviewers differ, with the reviewers' notes. */
const DisagreementsTable = ({ source, items }) => {
  const navigate = useNavigate();
  const list = Array.isArray(items) ? items : [];
  const ids = list.map((d) => d.row_id);
  const href = openRowsHref(source, ids);
  // The stored report sends no outputs; the row's link opens them.
  const hasOutput = list.some((d) => (d.output ?? d.input) != null);
  return (
    <Section
      variant="plain"
      title={`Disagreements · ${ids.length}`}
      actions={
        href ? (
          <Button
            size="small"
            variant="outlined"
            onClick={() => navigate(href)}
            data-testid="w7-open-disagreements"
          >
            Open rows
          </Button>
        ) : null
      }
      data-testid="w7-disagreements"
    >
      {ids.length ? (
        <Box
          sx={{
            overflowX: "auto",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.paper",
          }}
        >
          <Table
            size="small"
            sx={{ "& td, & th": { typography: "s2", borderColor: "divider" } }}
          >
            <TableHead>
              <TableRow sx={{ bgcolor: "background.subtle" }}>
                {["Row", hasOutput && "Output", "Judge", "Reviewer"]
                  .filter(Boolean)
                  .map((h) => (
                    <TableCell
                      key={h}
                      sx={{ fontWeight: 500, color: "text.secondary" }}
                    >
                      {h}
                    </TableCell>
                  ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {list.map((d, index) => {
                const rowLabel =
                  d.row_label || d.row_id || `Row ${index + 1}`;
                const judgeVerdict =
                  typeof d.judge === "object" ? d.judge?.verdict : d.judge;
                const judgeReason =
                  typeof d.judge === "object" ? d.judge?.reason : null;
                const humanVerdict =
                  typeof d.human === "object" ? d.human?.verdict : d.human;
                const humanNote =
                  typeof d.human === "object" ? d.human?.note : null;
                const humanBy =
                  typeof d.human === "object" ? d.human?.by : null;
                const humanAt =
                  typeof d.human === "object" ? d.human?.at : null;
                const outputText = d.output ?? d.input ?? "–";
                return (
                  <TableRow
                    key={d.row_id ?? index}
                    hover
                    data-testid={`w7-dis-${rowLabel}`}
                  >
                    <TableCell sx={{ ...cellSx, whiteSpace: "nowrap" }}>
                      <Button
                        size="small"
                        onClick={() => {
                          const one = openRowsHref(
                            source,
                            [d.row_id],
                            rowLabel,
                          );
                          if (one) navigate(one);
                        }}
                      >
                        {rowLabel}
                      </Button>
                    </TableCell>
                    {hasOutput ? (
                      <TableCell sx={{ ...cellSx, maxWidth: 360 }}>
                        <Typography
                          typography="s2"
                          sx={{ wordBreak: "break-word" }}
                        >
                          {outputText}
                        </Typography>
                      </TableCell>
                    ) : null}
                    <TableCell sx={{ ...cellSx, maxWidth: 280 }}>
                      <Typography typography="s2" fontWeight={500}>
                        {judgeVerdict ?? "—"}
                      </Typography>
                      {judgeReason ? (
                        <Typography typography="s3" color="text.secondary">
                          {judgeReason}
                        </Typography>
                      ) : null}
                    </TableCell>
                    <TableCell sx={{ ...cellSx, maxWidth: 260 }}>
                      <Typography typography="s2" fontWeight={500}>
                        {humanVerdict ?? "—"}
                      </Typography>
                      {humanNote ? (
                        <Typography typography="s2">“{humanNote}”</Typography>
                      ) : null}
                      {(humanBy || agoText(humanAt)) ? (
                        <Typography typography="s3" color="text.secondary">
                          {[
                            humanBy,
                            agoText(humanAt) &&
                              (agoText(humanAt) === "now"
                                ? "just now"
                                : `${agoText(humanAt)} ago`),
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </Typography>
                      ) : null}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary">
          The judge agrees with the reviewers on every labelled row.
        </Typography>
      )}
    </Section>
  );
};

DisagreementsTable.propTypes = {
  source: PropTypes.object,
  items: PropTypes.array,
};

export default DisagreementsTable;
