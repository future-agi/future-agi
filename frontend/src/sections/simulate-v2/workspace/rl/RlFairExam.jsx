import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

/* The names behind a warning, one a line, in its hover. */
const NamesTip = ({ names }) => (
  <Box sx={{ maxWidth: 320 }}>
    {names.slice(0, 8).map((n) => (
      <Box key={n}>{n}</Box>
    ))}
    {names.length > 8 && <Box>{`+ ${names.length - 8} more`}</Box>}
  </Box>
);
NamesTip.propTypes = { names: PropTypes.array.isRequired };

/*
  "Is this a fair exam?": the split's warnings (fairExamOf). `line` is the
  one-line form for the Lock step; the default is a list with a fix hint, for
  the split drawer. Warnings only, never a block.
*/
export default function RlFairExam({ issues, line }) {
  if (!issues.length) return null;
  const tip = (i, child) =>
    i.names.length ? (
      <Tooltip arrow title={<NamesTip names={i.names} />}>
        {child}
      </Tooltip>
    ) : (
      child
    );
  if (line)
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ typography: "s3", color: "status.warning.fg", flexWrap: "wrap" }}
      >
        <Iconify icon="solar:danger-triangle-linear" width={14} />
        <Box component="span">Not a fair exam yet:</Box>
        {issues.map((i, n) =>
          tip(
            i,
            <Box key={i.id} component="span">
              {i.label}
              {n < issues.length - 1 ? " ·" : ""}
            </Box>,
          ),
        )}
      </Stack>
    );
  return (
    <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
      <Typography sx={{ typography: "s2", fontWeight: 600, px: 1.5, py: 1 }}>
        Is this a fair exam?
      </Typography>
      {issues.map((i) => (
        <Stack
          key={i.id}
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 1.5, minHeight: 36, borderTop: 1, borderColor: "divider" }}
        >
          <Iconify
            icon="solar:danger-triangle-linear"
            width={14}
            sx={{ color: "status.warning.fg", flexShrink: 0 }}
          />
          {tip(
            i,
            <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
              {i.label}
            </Typography>,
          )}
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
          >
            {i.hint}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}
RlFairExam.propTypes = {
  issues: PropTypes.array.isRequired,
  line: PropTypes.bool,
};
