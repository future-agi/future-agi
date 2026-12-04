import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import CodeBlock from "src/components/code-block";
import { FILE_NAME, MANAGED, YAML_SAMPLE } from "./configPlan";

/*
  What the file manages and what was applied (T38): each managed setting with
  its "Managed by futureagi.yaml" label, a drift note where someone edited it
  in the console since the last apply (flagged, never blocked), and the recent
  changes with Roll back only where it's possible.
*/
const cell = {
  typography: "s2",
  py: 0.875,
  px: 1,
  borderBottom: 1,
  borderColor: "divider",
  verticalAlign: "top",
  textAlign: "left",
};
const head = {
  ...cell,
  typography: "s3",
  color: "text.tertiary",
  fontWeight: 500,
};
const MONO = "ui-monospace, Menlo, monospace";

export function ManagedSettings() {
  return (
    <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
      <Box component="thead">
        <Box component="tr">
          {["Setting", "Kind", "State"].map((h) => (
            <Box component="th" key={h} sx={head}>
              {h}
            </Box>
          ))}
        </Box>
      </Box>
      <Box component="tbody">
        {MANAGED.map((m) => (
          <Box component="tr" key={m.path}>
            <Box component="td" sx={{ ...cell, fontFamily: MONO }}>
              {m.path}
            </Box>
            <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
              {m.kind}
            </Box>
            <Box component="td" sx={cell}>
              <Tooltip
                title={
                  m.drift
                    ? "Changed in the console since the last apply"
                    : `Matches ${FILE_NAME}`
                }
                placement="top"
              >
                <Typography
                  component="span"
                  sx={{
                    typography: "s2",
                    color: m.drift ? "status.warning.fg" : "text.secondary",
                  }}
                >
                  {m.drift ? "Drift" : "In sync"}
                </Typography>
              </Tooltip>
            </Box>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

export function FileSample() {
  return <CodeBlock code={YAML_SAMPLE} />;
}

export function RecentChanges({ items }) {
  const [rolled, setRolled] = useState({});
  const [ask, setAsk] = useState(null);
  return (
    <>
      <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
        <Box component="thead">
          <Box component="tr">
            {["Change", "What", "Who", "When", ""].map((h) => (
              <Box component="th" key={h || "act"} sx={head}>
                {h}
              </Box>
            ))}
          </Box>
        </Box>
        <Box component="tbody">
          {items.map((c) => (
            <Box component="tr" key={c.id}>
              <Box component="td" sx={{ ...cell, fontFamily: MONO }}>
                {c.id}
              </Box>
              <Box component="td" sx={cell}>
                {`${c.kind} · ${c.profile}`}
                <Typography
                  component="span"
                  sx={{ typography: "s3", color: "text.tertiary", ml: 1 }}
                >
                  {c.summary}
                </Typography>
              </Box>
              <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                {c.by}
              </Box>
              <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                {c.at}
              </Box>
              <Box component="td" sx={{ ...cell, textAlign: "right" }}>
                {rolled[c.id] ? (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    Rolled back
                  </Typography>
                ) : c.rollback ? (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => setAsk(c)}
                  >
                    Roll back
                  </Button>
                ) : (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    Irreversible
                  </Typography>
                )}
              </Box>
            </Box>
          ))}
        </Box>
      </Box>
      {ask && (
        <ConfirmDialog
          open
          onClose={() => setAsk(null)}
          title={`Roll back ${ask.id}?`}
          content={
            <Stack spacing={1.25}>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {`Restores ${ask.profile} to before this change`}
              </Typography>
              <CodeBlock
                code={`fi config rollback --profile ${ask.profile} --change ${ask.id}`}
              />
            </Stack>
          }
          action={
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => {
                setRolled((r) => ({ ...r, [ask.id]: true }));
                setAsk(null);
              }}
            >
              Roll back
            </Button>
          }
        />
      )}
    </>
  );
}

RecentChanges.propTypes = { items: PropTypes.array.isRequired };
