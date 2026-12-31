import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Chip,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { fDate } from "src/utils/format-time";
import useSourceParams from "./useSourceParams";
import SourceDrawer from "./SourceDrawer";
import ReviewRefreshDrawer from "./ReviewRefreshDrawer";
import { plural, purposeLabel, SOURCES_COPY } from "./sources.constants";

const REFRESH = SOURCES_COPY.refresh;

export default function SourcesTable({
  envId,
  sources,
  generation,
  writable = false,
}) {
  const { sourceId, sourceTab, openSource, closeSource } = useSourceParams();
  const [refreshId, setRefreshId] = useState(null);
  const selected = sources.find((row) => row.source_id === sourceId);
  const refreshing = sources.find((row) => row.source_id === refreshId);
  if (!sources.length) return null;
  const showVisibility = sources.some((source) => source.visibility);
  const showUpdated = sources.some((source) => source.updated_at);
  const showUsage =
    sources.some((source) => Array.isArray(source.used_by)) ||
    (generation?.state === "completed" &&
      sources.some(
        (source) =>
          source.review_id && source.review_id === generation.review_id,
      ));
  const columns = [
    "Source",
    "Type",
    "Used as",
    showVisibility && "Who reads it",
    "State",
    showUpdated && "Updated",
    showUsage && "Used by",
  ].filter(Boolean);
  return (
    <>
      <Box sx={{ overflowX: "auto" }}>
        <Table size="small" aria-label="Environment sources">
          <TableHead>
            <TableRow>
              {columns.map((label) => (
                <TableCell key={label}>{label}</TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {sources.map((row) => (
              <TableRow key={row.source_id}>
                <TableCell>
                  <Button
                    variant="outlined"
                    color="inherit"
                    onClick={() => openSource(row.source_id)}
                  >
                    {row.filename || "Source file"}
                  </Button>
                </TableCell>
                <TableCell>
                  {row.filename?.includes(".")
                    ? row.filename.split(".").pop().toUpperCase()
                    : "—"}
                </TableCell>
                <TableCell>{purposeLabel(row.purpose)}</TableCell>
                {showVisibility && (
                  <TableCell>
                    {{
                      agent_visible: "Tested agent",
                      evaluator_only: "Evaluator only",
                    }[row.visibility] || "—"}
                  </TableCell>
                )}
                <TableCell>
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <span>
                      {row.unsaved == null
                        ? "—"
                        : row.unsaved
                          ? "Draft"
                          : "Saved"}
                      {row.rejected_count > 0 &&
                        " · " + row.rejected_count + " rejected"}
                    </span>
                    {row.changed_upstream && (
                      <Tooltip title={REFRESH.changedHint}>
                        <Chip
                          size="small"
                          color="warning"
                          variant="outlined"
                          label={REFRESH.changed}
                        />
                      </Tooltip>
                    )}
                    {row.changed_upstream && writable && (
                      <Tooltip
                        title={
                          row.changed_upstream.review_hold
                            ? REFRESH.draftFirst
                            : ""
                        }
                      >
                        <span>
                          <Button
                            size="small"
                            variant="outlined"
                            disabled={Boolean(row.changed_upstream.review_hold)}
                            aria-label={REFRESH.openFor(
                              row.filename || "Source file",
                            )}
                            onClick={() => setRefreshId(row.source_id)}
                          >
                            {REFRESH.open}
                          </Button>
                        </span>
                      </Tooltip>
                    )}
                  </Stack>
                </TableCell>
                {showUpdated && (
                  <TableCell>
                    {row.updated_at ? fDate(row.updated_at) : "—"}
                  </TableCell>
                )}
                {showUsage && (
                  <TableCell>
                    {Array.isArray(row.used_by)
                      ? plural(row.used_by.length, "scenario")
                      : row.review_id && row.review_id === generation?.review_id
                        ? plural(
                            (generation.generated_scenarios || []).filter(
                              (scenario) =>
                                scenario.citations?.some(
                                  (c) => c.source_id === row.source_id,
                                ),
                            ).length,
                            "scenario",
                          )
                        : "—"}
                  </TableCell>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      {showVisibility && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", px: 2, py: 1 }}
        >
          In a run · Tested agent:{" "}
          {plural(
            sources.filter((source) => source.visibility === "agent_visible")
              .length,
            "file",
          )}{" "}
          · Evaluator only:{" "}
          {plural(
            sources.filter((source) => source.visibility === "evaluator_only")
              .length,
            "file",
          )}
        </Typography>
      )}
      {selected && (
        <SourceDrawer
          key={sourceId}
          envId={envId}
          source={selected}
          initialTab={sourceTab}
          onClose={closeSource}
        />
      )}
      {refreshing && (
        <ReviewRefreshDrawer
          key={refreshId}
          envId={envId}
          source={refreshing}
          onClose={() => setRefreshId(null)}
        />
      )}
    </>
  );
}
SourcesTable.propTypes = {
  envId: PropTypes.string.isRequired,
  sources: PropTypes.array.isRequired,
  generation: PropTypes.object,
  // Editors on an unlocked environment may review a changed file.
  writable: PropTypes.bool,
};
