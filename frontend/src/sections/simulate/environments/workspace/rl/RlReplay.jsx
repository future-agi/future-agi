import PropTypes from "prop-types";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
} from "@mui/material";
import { RL_ATTEMPT_COPY, RL_TABLE_SX, toolOutput } from "./rl.constants";

const COPY = RL_ATTEMPT_COPY;
const MONO = {
  fontFamily: "ui-monospace, Menlo, monospace",
  typography: "s3",
};

// Rows keep the table height as a minimum and grow with their text; a fixed layout lets
// a long payload wrap instead of widening the table. 9px padding and the 1px rule centre
// one 16px line in the 36px row.
const REPLAY_SX = {
  ...RL_TABLE_SX,
  tableLayout: "fixed",
  "& td": {
    ...RL_TABLE_SX["& td"],
    whiteSpace: "normal",
    py: 1.125,
    verticalAlign: "top",
    overflowWrap: "anywhere",
  },
  // The # column; set here because "& td" outranks a cell's own sx.
  "& td:first-of-type": {
    typography: "s3",
    fontVariantNumeric: "tabular-nums",
    whiteSpace: "nowrap",
    color: "text.tertiary",
  },
};
const NUMBER_SX = { width: 32 };

function StepText({ step }) {
  if (step.role !== "tool") return step.text ?? null;
  return (
    <>
      <Box sx={MONO}>{`${step.tool}(${JSON.stringify(step.arguments)})`}</Box>
      <Box
        sx={{
          ...MONO,
          color: step.ok === false ? "status.danger.fg" : "text.tertiary",
        }}
      >
        {`→ ${toolOutput(step.output)}`}
      </Box>
    </>
  );
}
StepText.propTypes = { step: PropTypes.object.isRequired };

// An outside agent's attempt in order: what the customer said, the agent's replies and
// the tool calls it made through the environment, each with its output.
export default function RlReplay({ steps }) {
  return (
    <Table size="small" sx={REPLAY_SX}>
      <TableHead>
        <TableRow>
          <TableCell sx={NUMBER_SX}>{COPY.steps.number}</TableCell>
          <TableCell sx={{ width: 84 }}>{COPY.steps.who}</TableCell>
          <TableCell>{COPY.steps.step}</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {steps.map((step, index) => (
          <TableRow key={index}>
            <TableCell sx={NUMBER_SX}>{index + 1}</TableCell>
            <TableCell sx={{ color: "text.tertiary" }}>
              {COPY.who[step.role] ?? step.role}
            </TableCell>
            <TableCell>
              <StepText step={step} />
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
RlReplay.propTypes = {
  // {role: "customer" | "agent", text} or {role: "tool", tool, arguments, ok, output}
  steps: PropTypes.arrayOf(PropTypes.object).isRequired,
};
