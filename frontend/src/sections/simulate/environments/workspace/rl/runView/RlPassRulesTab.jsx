import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { useRunPassRules } from "src/api/rl-training/runDetail";
import { isTruncated } from "src/components/tooltip/isTruncated";
import {
  NUM_SX,
  RL_RUN_VIEW_COPY,
  RL_TABLE_SX,
  RUN_CELL_SX,
  pct,
} from "../rl.constants";
import { RlTabEmpty, RlTabError, RlTableSkeleton } from "./RlTabStates";
import useShownData from "./useShownData";

const COPY = RL_RUN_VIEW_COPY.rules;

const HEADERS = [
  { label: COPY.columns.rule, sx: RUN_CELL_SX, width: "50%" },
  { label: COPY.columns.checked, sx: NUM_SX, width: 44 },
  { label: COPY.columns.rate, sx: NUM_SX, width: 32 },
];

// The rule's name, cut with an ellipsis, and its Judge or Code tag. The hover holds the full
// name when it's cut and the most common failure when the API sends one.
function RuleName({ rule }) {
  const nameRef = useRef(null);
  const [cut, setCut] = useState(false);
  const lines = [
    cut && rule.name,
    rule.commonSentence && COPY.failure(rule.commonSentence),
  ].filter(Boolean);
  return (
    <Tooltip
      arrow
      placement="top-start"
      title={
        lines.length ? lines.map((line) => <div key={line}>{line}</div>) : ""
      }
    >
      <Stack
        direction="row"
        alignItems="baseline"
        spacing={0.75}
        sx={{ minWidth: 0 }}
        onMouseEnter={() =>
          setCut(Boolean(nameRef.current && isTruncated(nameRef.current)))
        }
      >
        <Typography
          ref={nameRef}
          noWrap
          sx={{ typography: "s2", color: "text.primary", minWidth: 0 }}
        >
          {rule.name}
        </Typography>
        {COPY.kinds[rule.kind] && (
          <Typography
            component="span"
            sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
          >
            {COPY.kinds[rule.kind]}
          </Typography>
        )}
      </Stack>
    </Tooltip>
  );
}
RuleName.propTypes = { rule: PropTypes.object.isRequired };

// How often each pass rule held across the run's scored attempts.
export default function RlPassRulesTab({ envId, runId }) {
  const query = useRunPassRules(envId, runId);
  const rows = useShownData(query);

  if (query.isError && !rows) {
    return (
      <RlTabError
        title={COPY.loadError}
        error={query.error}
        onRetry={() => query.refetch()}
      />
    );
  }
  if (!rows) return <RlTableSkeleton headers={HEADERS} />;
  if (!rows.length) return <RlTabEmpty>{COPY.empty}</RlTabEmpty>;

  return (
    <Box sx={{ overflowX: "auto" }}>
      <Table size="small" sx={RL_TABLE_SX}>
        <TableHead>
          <TableRow>
            {HEADERS.map(({ label, sx }) => (
              <TableCell key={label} sx={sx}>
                {label}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((rule) => (
            <TableRow key={rule.ruleId}>
              <TableCell sx={RUN_CELL_SX}>
                <RuleName rule={rule} />
              </TableCell>
              <TableCell sx={NUM_SX}>
                {`${rule.passed.toLocaleString()}/${rule.checked.toLocaleString()}`}
              </TableCell>
              {/* the table's td colour beats a cell's own, so colour the text */}
              <TableCell sx={NUM_SX}>
                <Box component="span" sx={{ color: "text.primary" }}>
                  {pct(rule.passRate)}
                </Box>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
RlPassRulesTab.propTypes = {
  envId: PropTypes.string.isRequired,
  runId: PropTypes.string.isRequired,
};
