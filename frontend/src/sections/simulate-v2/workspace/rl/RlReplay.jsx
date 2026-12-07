import PropTypes from "prop-types";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
} from "@mui/material";
import { rewardTextOf } from "../../_mock/rlRuns";
import { rlControlOf } from "../../_mock/rlBrowser";
import { RlBrowserReplay } from "./RlBrowserParts";
import { TABLE_SX } from "./rlFormat";

const WHO = { customer: "Customer", tool: "Tool", model: "Model" };
const MONO = { fontFamily: "monospace", typography: "s3" };

/* One attempt step by step: the customer, each tool call and its result, the
   model's replies and the grade. A browser attempt replays its pages. Used by
   the attempt drawer and the Try a task drawer. */
export default function RlReplay({ env, envState, replay, keyId, startAt }) {
  return (
    <>
      {replay.browser && (
        <RlBrowserReplay
          key={`${keyId}:${startAt}`}
          replay={replay}
          control={rlControlOf(env, envState)}
          startAt={startAt ?? undefined}
        />
      )}
      {!replay.browser && (
        <Table size="small" sx={TABLE_SX}>
          <TableHead>
            <TableRow>
              <TableCell sx={{ width: 32 }}>#</TableCell>
              <TableCell sx={{ width: 84 }}>Who</TableCell>
              <TableCell>Step</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {replay.steps.map((s) => {
              const result = s.who === "result";
              const bad = s.failing || (result && s.reward === 0);
              return (
                <TableRow
                  key={s.n}
                  sx={{ "& td": { verticalAlign: "top", py: 0.5 } }}
                >
                  <TableCell
                    sx={{
                      typography: "s3",
                      color: "text.tertiary",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {s.n}
                  </TableCell>
                  <TableCell
                    sx={{
                      typography: "s2",
                      color: result ? "text.primary" : "text.tertiary",
                      fontWeight: result ? 600 : 400,
                    }}
                  >
                    {result ? "Result" : WHO[s.who]}
                  </TableCell>
                  <TableCell
                    sx={{
                      typography: "s2",
                      color: bad ? "status.danger.fg" : "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {s.who === "tool" ? (
                      <>
                        <Box component="span" sx={MONO}>
                          {s.text}
                        </Box>
                        <Box
                          component="div"
                          sx={{
                            ...MONO,
                            color: s.failing
                              ? "status.danger.fg"
                              : "text.tertiary",
                          }}
                        >
                          {`→ ${s.result}`}
                        </Box>
                      </>
                    ) : result ? (
                      <>
                        <Box component="span" sx={{ fontWeight: 600 }}>
                          {s.text}
                        </Box>
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {s.reward == null
                            ? ` · ${rewardTextOf(s.reward)}`
                            : ` · reward ${s.reward} · reward v1`}
                        </Box>
                        {s.failedCheck && (
                          <Box component="div" sx={{ typography: "s3" }}>
                            {`Not met: ${s.failedCheck}`}
                          </Box>
                        )}
                      </>
                    ) : (
                      s.text
                    )}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      )}
    </>
  );
}
RlReplay.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  replay: PropTypes.object.isRequired,
  keyId: PropTypes.string,
  /* Opens a browser replay on this step (0-based). */
  startAt: PropTypes.number,
};
