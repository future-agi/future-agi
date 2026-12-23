// The experiment row drawer's results table: one row per setup (letter,
// name), its output and each eval's score. A setup's row expands to its full
// output (diff, agent flow, media); a score opens that eval's details.
import React, { Fragment } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import AudioCellPlayer from "src/sections/common/Media/AudioCellPlayer";
import { mediaRefOf } from "src/sections/common/Media/mediaRef";
import {
  cellMetrics,
  evalColumnFor,
  formatMetrics,
  metricsTitle,
  previewIsComplete,
  previewText,
  reasonColumnFor,
} from "./experimentRowModel";
import { letterBadgeSx } from "./letterBadgeSx";

const LetterBadge = ({ letter, paletteIndex }) => {
  if (!letter) {
    return (
      <Box
        sx={{
          px: 0.5,
          height: 18,
          borderRadius: 0.5,
          display: "inline-flex",
          alignItems: "center",
          bgcolor: "action.hover",
          color: "text.secondary",
          typography: "s3",
          flexShrink: 0,
        }}
      >
        Base
      </Box>
    );
  }
  return (
    <Box
      data-testid="experiment-row-letter"
      sx={{
        minWidth: 18,
        height: 18,
        px: letter.length > 1 ? 0.5 : 0,
        borderRadius: 0.5,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        ...letterBadgeSx(paletteIndex),
        typography: "s3",
        fontWeight: "fontWeightSemiBold",
        lineHeight: 1,
      }}
    >
      {letter}
    </Box>
  );
};

LetterBadge.propTypes = {
  letter: PropTypes.string,
  paletteIndex: PropTypes.number,
};

const OutputPreview = ({ col, value }) => {
  if (value?.status === "running") {
    return <Skeleton variant="rounded" width={120} height={20} />;
  }
  if (value?.status === "error") {
    return (
      <Typography typography="s2" color="error.main">
        Error
      </Typography>
    );
  }
  const type = col?.data_type;
  if (type === "audio") {
    const mediaRef = mediaRefOf(value?.cell_value ?? value?.cellValue, {
      columnType: "audio",
    });
    return mediaRef ? (
      <AudioCellPlayer mediaRef={mediaRef} />
    ) : (
      <Typography typography="s2" color="text.disabled">
        —
      </Typography>
    );
  }
  if (col?.is_agent || col?.isAgent) {
    return (
      <Typography typography="s2" color="text.secondary">
        Agent flow · expand to see steps
      </Typography>
    );
  }
  if (["image", "images", "document"].includes(type)) {
    return (
      <Typography typography="s2" color="text.secondary">
        {type === "document" ? "Document" : "Image"} · expand to view
      </Typography>
    );
  }
  const text = previewText(value);
  return (
    <Typography
      typography="s2"
      color={text ? "text.primary" : "text.disabled"}
      sx={{
        display: "-webkit-box",
        WebkitLineClamp: 2,
        WebkitBoxOrient: "vertical",
        overflow: "hidden",
        wordBreak: "break-word",
      }}
    >
      {text || "—"}
    </Typography>
  );
};

OutputPreview.propTypes = { col: PropTypes.object, value: PropTypes.object };

// Latency · tokens · cost of the setup's call, as recorded by the backend.
const OutputMetrics = ({ cell }) => {
  if (!cell || cell.status === "running" || cell.status === "error") {
    return null;
  }
  const metrics = cellMetrics(cell);
  const text = formatMetrics(metrics);
  if (!text) return null;
  return (
    <Typography
      data-testid="experiment-row-metrics"
      typography="s3"
      color="text.disabled"
      title={metricsTitle(metrics)}
      sx={{ display: "block", mt: 0.5, fontVariantNumeric: "tabular-nums" }}
    >
      {text}
    </Typography>
  );
};

OutputMetrics.propTypes = { cell: PropTypes.object };

export default function ExperimentRowResults({
  row,
  columnConfig,
  setups,
  evalNames,
  expanded,
  onToggle,
  renderScore,
  onOpenEval,
  renderOutput,
}) {
  const headSx = {
    typography: "s3",
    color: "text.secondary",
    fontWeight: "fontWeightRegular",
    py: 0.75,
    whiteSpace: "nowrap",
  };
  const colCount = 2 + evalNames.length;
  const manyGroups =
    new Set(setups.filter((s) => !s.isBase).map((s) => s.groupName)).size > 1;
  return (
    <Box sx={{ overflowX: "auto" }}>
      <Table size="small" data-testid="experiment-row-results">
        <TableHead>
          <TableRow>
            <TableCell sx={{ ...headSx, width: 200 }}>Setup</TableCell>
            <TableCell sx={{ ...headSx, minWidth: 200 }}>Output</TableCell>
            {evalNames.map((name) => (
              <TableCell key={name} sx={headSx}>
                {name}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {setups.map((setup) => {
            const { col } = setup;
            // What expanding adds: the full output (unless the row's
            // preview already is it, as audio's player) and each eval's why.
            const showOutput = !previewIsComplete(col);
            const reasons = evalNames
              .map((name) => ({
                name,
                text: previewText(
                  row?.[reasonColumnFor(columnConfig, col, name)?.id],
                ),
              }))
              .filter((r) => r.text);
            const canExpand = showOutput || reasons.length > 0;
            const isOpen = canExpand && expanded.includes(col.id);
            return (
              <Fragment key={col.id}>
                <TableRow
                  hover={canExpand}
                  onClick={canExpand ? () => onToggle(col.id) : undefined}
                  data-testid="experiment-row-setup"
                  sx={{
                    cursor: canExpand ? "pointer" : "default",
                    "& > td": { borderBottom: isOpen ? "none" : undefined },
                  }}
                >
                  <TableCell sx={{ py: 1 }}>
                    <Box
                      component={canExpand ? ButtonBase : "div"}
                      {...(canExpand
                        ? {
                            "aria-expanded": isOpen,
                            "aria-label": `${isOpen ? "Collapse" : "Expand"} ${col.name}`,
                            "data-testid": "experiment-row-toggle",
                            onClick: (e) => {
                              e.stopPropagation();
                              onToggle(col.id);
                            },
                          }
                        : {})}
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 0.75,
                        maxWidth: "100%",
                        borderRadius: 0.5,
                        textAlign: "left",
                        "&.Mui-focusVisible": {
                          outline: "2px solid",
                          outlineColor: "primary.main",
                          outlineOffset: 2,
                        },
                      }}
                    >
                      <Iconify
                        icon={
                          isOpen
                            ? "solar:alt-arrow-down-linear"
                            : "solar:alt-arrow-right-linear"
                        }
                        width={14}
                        sx={{
                          color: "text.disabled",
                          flexShrink: 0,
                          visibility: canExpand ? "visible" : "hidden",
                        }}
                      />
                      <LetterBadge
                        letter={setup.letter}
                        paletteIndex={setup.paletteIndex}
                      />
                      <Typography
                        typography="s2"
                        fontWeight="fontWeightMedium"
                        noWrap
                        title={
                          manyGroups && setup.groupName
                            ? `${setup.groupName} · ${col.name}`
                            : col.name
                        }
                      >
                        {manyGroups && setup.groupName && (
                          <Box component="span" sx={{ color: "text.disabled" }}>
                            {setup.groupName} ·{" "}
                          </Box>
                        )}
                        {col.name}
                      </Typography>
                    </Box>
                  </TableCell>
                  <TableCell sx={{ py: 1 }}>
                    <OutputPreview col={col} value={row?.[col.id]} />
                    <OutputMetrics cell={row?.[col.id]} />
                  </TableCell>
                  {evalNames.map((name) => {
                    const evalCol = evalColumnFor(columnConfig, col, name);
                    return (
                      <TableCell key={name} sx={{ py: 1 }}>
                        {evalCol ? (
                          <ButtonBase
                            aria-label={`${name} details for ${col.name}`}
                            onClick={(e) => {
                              e.stopPropagation();
                              onOpenEval(evalCol, col);
                            }}
                            sx={{ borderRadius: 0.5 }}
                          >
                            {renderScore(evalCol)}
                          </ButtonBase>
                        ) : (
                          <Typography typography="s2" color="text.disabled">
                            —
                          </Typography>
                        )}
                      </TableCell>
                    );
                  })}
                </TableRow>
                {isOpen && (
                  <TableRow data-testid="experiment-row-detail">
                    <TableCell colSpan={colCount} sx={{ pt: 0, pb: 1.5 }}>
                      {showOutput && renderOutput(col)}
                      {reasons.length > 0 && (
                        <Box
                          data-testid="experiment-row-reasons"
                          sx={{
                            display: "grid",
                            gridTemplateColumns: "160px minmax(0, 1fr)",
                            columnGap: 2,
                            rowGap: 1,
                            mt: showOutput ? 1.5 : 0,
                            pl: 2.5,
                          }}
                        >
                          {reasons.map((r) => (
                            <Fragment key={r.name}>
                              <Typography
                                typography="s2"
                                color="text.secondary"
                                noWrap
                                title={r.name}
                              >
                                {r.name}
                              </Typography>
                              <Typography
                                typography="s2"
                                sx={{ whiteSpace: "pre-wrap" }}
                              >
                                {r.text}
                              </Typography>
                            </Fragment>
                          ))}
                        </Box>
                      )}
                    </TableCell>
                  </TableRow>
                )}
              </Fragment>
            );
          })}
        </TableBody>
      </Table>
    </Box>
  );
}

ExperimentRowResults.propTypes = {
  row: PropTypes.object,
  columnConfig: PropTypes.array,
  setups: PropTypes.array.isRequired,
  evalNames: PropTypes.array.isRequired,
  expanded: PropTypes.array.isRequired,
  onToggle: PropTypes.func.isRequired,
  renderScore: PropTypes.func.isRequired,
  onOpenEval: PropTypes.func.isRequired,
  renderOutput: PropTypes.func.isRequired,
};
