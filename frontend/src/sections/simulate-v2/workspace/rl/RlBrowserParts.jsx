import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { SectionCard } from "../../components/primitives";
import { rlStepRowsOf, stepTextOf } from "../../_mock/rlBrowser";
import BrowserApp, {
  deriveState,
  focusOf,
  urlFor,
} from "../../run/stages/BrowserApps";
import { KvRows } from "./RlParts";
import { CELL_SX, TABLE_SX } from "./rlFormat";

const MONO = { fontFamily: "monospace", typography: "s3" };
const KIND = { page: "Page agent", screen: "Screen agent" };

/* One line per kind; the kind is named only when both are listed. */
function Kinds({ items }) {
  return items.map((it) => (
    <Box key={it.kind}>
      {items.length > 1 && (
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {`${KIND[it.kind]} · `}
        </Box>
      )}
      {it.text}
    </Box>
  ));
}
Kinds.propTypes = { items: PropTypes.array.isRequired };

/*
  What a session gets and sends each step on a browser environment, as the
  same key-value sheet the rest of the tab uses.
*/
export function RlStepSheet({ env, envState }) {
  const sheet = rlStepRowsOf(env, envState);
  return (
    <SectionCard dense title="Each step">
      <KvRows
        rows={[
          {
            k: "Observation",
            v: <Kinds items={sheet.observation} />,
          },
          { k: "Actions", v: <Kinds items={sheet.actions} /> },
          {
            k: "Sites",
            v: (
              <>
                {sheet.sites.join(", ") || "None"}
                {sheet.simulated > 0 && (
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    {` · ${sheet.simulated} simulated, reset before each session`}
                  </Box>
                )}
              </>
            ),
          },
          { k: "Reward", v: sheet.reward },
        ]}
      />
    </SectionCard>
  );
}
RlStepSheet.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object,
};

/*
  An attempt on a browser environment: the page at the step you pick, each
  step the agent sent, then what the simulated site recorded.
*/
export function RlBrowserReplay({ replay, control, startAt }) {
  const agent = replay.steps.filter((s) => s.who === "agent");
  const [picked, setPicked] = useState(startAt ?? null);
  const index = Math.min(picked ?? agent.length - 1, agent.length - 1);
  const shown = agent.slice(0, index + 1);
  const state = deriveState(replay.app, shown);
  return (
    <Stack spacing={2}>
      <Box>
        <Box
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: "8px",
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              px: 1.25,
              py: 0.75,
              borderBottom: 1,
              borderColor: "divider",
              bgcolor: "background.neutral",
            }}
          >
            <Typography noWrap sx={{ ...MONO, color: "text.tertiary" }}>
              {urlFor(replay.app, state)}
            </Typography>
          </Box>
          <Box sx={{ position: "relative", height: 240 }}>
            <BrowserApp
              app={replay.app}
              state={state}
              focus={focusOf(agent[index])}
            />
          </Box>
        </Box>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
          {`Step ${index + 1} of ${agent.length}${control === "screen" ? " · screenshot 1280 × 800" : ""}`}
        </Typography>
      </Box>

      <Table size="small" sx={TABLE_SX}>
        <TableHead>
          <TableRow>
            <TableCell sx={{ width: 32 }}>#</TableCell>
            <TableCell>{control === "screen" ? "Action" : "Step"}</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {replay.steps.map((s) => {
            const result = s.who === "result";
            const bad = s.failing || (result && s.reward === 0);
            return (
              <TableRow
                key={s.n}
                hover={!result}
                onClick={result ? undefined : () => setPicked(s.n - 1)}
                sx={{
                  cursor: result ? "default" : "pointer",
                  ...(!result &&
                    s.n - 1 === index && { bgcolor: "action.selected" }),
                  "& td": { verticalAlign: "top", py: 0.5 },
                }}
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
                    ...CELL_SX,
                    color: bad ? "status.danger.fg" : "text.secondary",
                    minWidth: 0,
                  }}
                >
                  {result ? (
                    <>
                      <Box component="span" sx={{ fontWeight: 600 }}>
                        {s.text}
                      </Box>
                      <Box component="span" sx={{ color: "text.tertiary" }}>
                        {s.reward == null
                          ? " · not scored"
                          : ` · reward ${s.reward} · reward v1`}
                      </Box>
                      {s.failedCheck && (
                        <Box component="div" sx={{ typography: "s3" }}>
                          {`Not met: ${s.failedCheck}`}
                        </Box>
                      )}
                    </>
                  ) : (
                    <Box component="span" sx={MONO}>
                      {stepTextOf(s, control)}
                    </Box>
                  )}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>

      {replay.changes.length > 0 && (
        <Box>
          <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.5 }}>
            {`Site state${replay.host ? ` · ${replay.host}` : ""}`}
          </Typography>
          <Table size="small" sx={TABLE_SX}>
            <TableHead>
              <TableRow>
                <TableCell>Record</TableCell>
                <TableCell>Before</TableCell>
                <TableCell>After</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {replay.changes.map((c) => (
                <TableRow key={c.record}>
                  <TableCell sx={{ ...CELL_SX, ...MONO }}>{c.record}</TableCell>
                  <TableCell sx={CELL_SX}>{c.before}</TableCell>
                  <TableCell
                    sx={{
                      ...CELL_SX,
                      color:
                        c.result === "Committed"
                          ? "text.primary"
                          : "text.tertiary",
                    }}
                  >
                    {c.after}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
    </Stack>
  );
}
RlBrowserReplay.propTypes = {
  replay: PropTypes.object.isRequired,
  control: PropTypes.string,
  /* Opens on this step (0-based), e.g. from a screenshot in Files. */
  startAt: PropTypes.number,
};
