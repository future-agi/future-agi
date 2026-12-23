import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import SandboxIcon from "../components/SandboxIcon";
import { CODE_FONT } from "../lib/codeCells";
import { richResult } from "../lib/richResult";

/** Printed text of a cell. Wide lines scroll, so columns stay in line. */
export function CodeText({ children, testId, color = "text.primary", sx }) {
  return (
    <Box
      component="pre"
      data-testid={testId}
      sx={{
        ...CODE_FONT,
        m: 0,
        color,
        whiteSpace: "pre",
        overflow: "auto",
        maxHeight: 420,
        ...sx,
      }}
    >
      {children}
    </Box>
  );
}

CodeText.propTypes = {
  children: PropTypes.node,
  testId: PropTypes.string,
  color: PropTypes.string,
  sx: PropTypes.object,
};

function ResultImage({ image, text, name }) {
  const [broken, setBroken] = useState(false);
  if (broken) {
    return (
      <Typography typography="s2" color="text.secondary">
        This picture can&apos;t be shown. {text}
      </Typography>
    );
  }
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        gap: 0.5,
      }}
    >
      <Box
        component="img"
        src={image.src}
        alt={text || name}
        data-testid="code-cell-image"
        onError={() => setBroken(true)}
        // Charts are drawn for paper: dark labels on a transparent or white ground.
        sx={{
          display: "block",
          maxWidth: "100%",
          maxHeight: 520,
          objectFit: "contain",
          bgcolor: "common.white",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 0.5,
        }}
      />
      <Button
        component="a"
        href={image.src}
        download={`${name}.${image.extension}`}
        size="small"
        color="inherit"
        startIcon={<SandboxIcon name="download" size={14} />}
        data-testid="code-cell-download"
      >
        Download
      </Button>
    </Box>
  );
}

ResultImage.propTypes = {
  image: PropTypes.shape({
    src: PropTypes.string.isRequired,
    extension: PropTypes.string.isRequired,
  }).isRequired,
  text: PropTypes.string,
  name: PropTypes.string.isRequired,
};

function ResultTable({ table }) {
  return (
    <Box>
      <Box sx={{ maxWidth: "100%", maxHeight: 420, overflow: "auto" }}>
        <Box
          component="table"
          data-testid="code-cell-table"
          sx={{
            ...CODE_FONT,
            borderCollapse: "collapse",
            "& th, & td": {
              px: 1,
              py: 0.25,
              textAlign: "right",
              whiteSpace: "nowrap",
              borderBottom: "1px solid",
              borderColor: "divider",
            },
            "& th": { fontWeight: "fontWeightMedium" },
          }}
        >
          <tbody>
            {table.rows.map((row, index) => (
              // The rows are one fixed answer: their order never changes.
              <tr key={index}>
                {row.map((cell, column) => {
                  const Cell = cell.head ? "th" : "td";
                  return (
                    <Cell key={column} colSpan={cell.span} rowSpan={cell.down}>
                      {cell.text}
                    </Cell>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </Box>
      </Box>
      {(table.more > 0 || table.caption) && (
        <Typography typography="s2" color="text.secondary" sx={{ pt: 0.5 }}>
          {[
            table.caption,
            table.more > 0 && `${table.more} more rows not shown`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      )}
    </Box>
  );
}

ResultTable.propTypes = {
  table: PropTypes.shape({
    rows: PropTypes.array.isRequired,
    more: PropTypes.number,
    caption: PropTypes.string,
  }).isRequired,
};

/** One result of a cell: a chart, a table or text. */
export default function CodeResult({ result, name }) {
  const { image, table, text, omitted } = useMemo(
    () => richResult(result),
    [result],
  );
  return (
    <>
      {image && <ResultImage image={image} text={text} name={name} />}
      {!image && table && <ResultTable table={table} />}
      {!image && !table && text && (
        <CodeText testId="code-cell-result">{text}</CodeText>
      )}
      {omitted && (
        <Typography typography="s2" color="text.secondary">
          {omitted}
        </Typography>
      )}
    </>
  );
}

CodeResult.propTypes = {
  result: PropTypes.any,
  name: PropTypes.string.isRequired,
};
