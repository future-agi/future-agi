import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

export default function OffDiagnostic({ facts, rows }) {
  if (rows) return <RecoveryDiagnostic rows={rows} />;
  return <LegacyDiagnostic facts={facts} />;
}

function RecoveryDiagnostic({ rows }) {
  return (
    <Box
      component="table"
      role="table"
      aria-label="Sandbox diagnostic"
      sx={{
        width: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        borderSpacing: 0,
        tableLayout: "fixed",
        textAlign: "left",
        "& tr + tr > *": {
          borderTop: { xs: 0, sm: "1px solid" },
          borderColor: { sm: "divider" },
        },
        "& tr + tr": {
          borderTop: { xs: "1px solid", sm: 0 },
          borderColor: { xs: "divider" },
        },
      }}
    >
      <Box component="tbody" role="rowgroup">
        {rows.map(({ label, value }) => (
          <Box
            component="tr"
            role="row"
            key={label}
            sx={{ display: { xs: "grid", sm: "table-row" } }}
          >
            <Typography
              component="th"
              scope="row"
              role="rowheader"
              variant="s3"
              color="text.secondary"
              sx={{
                width: { sm: "29%" },
                fontWeight: "fontWeightMedium",
                px: 1.25,
                pt: 0.75,
                pb: { xs: 0, sm: 0.75 },
                verticalAlign: "top",
              }}
            >
              {label}
            </Typography>
            <Typography
              component="td"
              role="cell"
              variant="s2"
              color="text.primary"
              sx={{
                px: 1.25,
                pt: { xs: 0, sm: 0.75 },
                pb: 0.75,
                whiteSpace: label === "Checked at" ? "nowrap" : "normal",
                overflowWrap: "anywhere",
              }}
            >
              {value}
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

function LegacyDiagnostic({ facts }) {
  return (
    <Box role="group" aria-label="Sandbox diagnostic" sx={{ width: 1 }}>
      <Box
        component="dl"
        sx={{
          m: 0,
          textAlign: "left",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          "& > div + div": { borderTop: "1px solid", borderColor: "divider" },
        }}
      >
        {facts.map(({ label, value }) => (
          <Box
            key={label}
            sx={{
              display: "grid",
              gridTemplateColumns: "minmax(0, 2fr) minmax(0, 5fr)",
              gap: 1,
              alignItems: "baseline",
              px: 1.25,
              py: 0.75,
              overflowWrap: "anywhere",
            }}
          >
            <Typography component="dt" variant="s3" color="text.secondary">
              {label}
            </Typography>
            <Typography
              component="dd"
              variant="s2"
              color="text.primary"
              sx={{ m: 0 }}
            >
              {value}
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

const rowsType = PropTypes.arrayOf(
  PropTypes.shape({
    label: PropTypes.string.isRequired,
    value: PropTypes.string.isRequired,
  }),
);
OffDiagnostic.propTypes = { facts: rowsType, rows: rowsType };
LegacyDiagnostic.propTypes = { facts: rowsType.isRequired };
RecoveryDiagnostic.propTypes = { rows: rowsType.isRequired };
