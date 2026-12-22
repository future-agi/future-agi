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
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { getUniqueColorPalette } from "src/utils/utils";
import AudioCellPlayer from "src/sections/common/Media/AudioCellPlayer";
import { mediaRefOf } from "src/sections/common/Media/mediaRef";
import { evalColumnFor, previewText } from "./experimentRowModel";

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
  const color = getUniqueColorPalette(paletteIndex ?? 0);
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
        bgcolor: color?.tagBackground
          ? alpha(color.tagBackground, 0.14)
          : "action.hover",
        color: color?.tagBackground ?? "text.secondary",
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
            const isOpen = expanded.includes(col.id);
            return (
              <Fragment key={col.id}>
                <TableRow
                  hover
                  onClick={() => onToggle(col.id)}
                  aria-expanded={isOpen}
                  data-testid="experiment-row-setup"
                  sx={{
                    cursor: "pointer",
                    "& > td": { borderBottom: isOpen ? "none" : undefined },
                  }}
                >
                  <TableCell sx={{ py: 1 }}>
                    <Box
                      sx={{ display: "flex", alignItems: "center", gap: 0.75 }}
                    >
                      <Iconify
                        icon={
                          isOpen
                            ? "solar:alt-arrow-down-linear"
                            : "solar:alt-arrow-right-linear"
                        }
                        width={14}
                        sx={{ color: "text.disabled", flexShrink: 0 }}
                      />
                      <LetterBadge
                        letter={setup.letter}
                        paletteIndex={setup.paletteIndex}
                      />
                      <Typography
                        typography="s2"
                        fontWeight="fontWeightMedium"
                        noWrap
                        title={col.name}
                      >
                        {col.name}
                      </Typography>
                    </Box>
                  </TableCell>
                  <TableCell sx={{ py: 1 }}>
                    <OutputPreview col={col} value={row?.[col.id]} />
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
                      {renderOutput(col)}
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
