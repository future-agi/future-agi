import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import { ROW_HEIGHT } from "src/theme/sizes";
import { formatCount, formatPercent } from "./insightsFormat";
import { compareModel, groupDays, pointsText } from "./insightsCompare";
import { CitationChip } from "./Citation";

// A report that compares two groups (a change explanation's Report: the
// units that ran a prompt version against the ones that ran an earlier
// one, or the days after the change against the days before): what differs
// between them, each with units of both groups, then each category's share
// in either group, the ones that differ most first.

// What a split is by, in the about text.
const SPLIT_WORDS = {
  prompt: "the prompt version each ran",
  model: "the model each ran",
};

// The rows shown before "Show all".
const SHOWN = 6;
const NUMBER_SX = { fontVariantNumeric: "tabular-nums" };

function Share({ share, count, of }) {
  const tip = `${formatCount(count)} of ${formatCount(of)}`;
  return (
    <Tooltip title={tip} arrow describeChild>
      <Typography variant="s1" sx={NUMBER_SX}>
        {formatPercent(share)}
      </Typography>
    </Tooltip>
  );
}

Share.propTypes = {
  share: PropTypes.number.isRequired,
  count: PropTypes.number.isRequired,
  of: PropTypes.number.isRequired,
};

function GroupHead({ group, unitPlural }) {
  const days = groupDays(group.window);
  const read = `${formatCount(group.n)} ${unitPlural} read`;
  return (
    <Tooltip title={days ? `${read} · ${days}` : read} arrow describeChild>
      <span>{group.label}</span>
    </Tooltip>
  );
}

GroupHead.propTypes = {
  group: PropTypes.shape({
    label: PropTypes.string,
    window: PropTypes.array,
    n: PropTypes.number,
  }).isRequired,
  unitPlural: PropTypes.string.isRequired,
};

// The units of one group a statement cites, numbered after the ones before.
function Cited({ label, refs, first }) {
  if (!refs.length) return null;
  return (
    <Stack direction="row" alignItems="center" gap={0.25}>
      <Typography variant="s3" color="text.secondary" sx={{ mr: 0.25 }}>
        {label}
      </Typography>
      {refs.map((unitId, index) => (
        <CitationChip key={unitId} n={first + index} unitId={unitId} />
      ))}
    </Stack>
  );
}

Cited.propTypes = {
  label: PropTypes.string.isRequired,
  refs: PropTypes.arrayOf(PropTypes.string).isRequired,
  first: PropTypes.number.isRequired,
};

// What differs between the groups, a statement each, with the units of
// either group it cites.
function Differences({ statements, a, b }) {
  if (!statements.length) return null;
  return (
    <Stack
      component="ul"
      aria-label="What differs"
      spacing={1.5}
      sx={{ listStyle: "none", p: 0, m: 0, mb: 2 }}
    >
      {statements.map((statement) => (
        <Stack component="li" key={statement.id} spacing={0.5}>
          <Typography variant="s1" sx={{ fontWeight: "fontWeightMedium" }}>
            {statement.headline}
          </Typography>
          {statement.detail && (
            <Typography variant="s1" color="text.secondary">
              {statement.detail}
            </Typography>
          )}
          <Stack direction="row" flexWrap="wrap" columnGap={2} rowGap={0.5}>
            <Cited label={a.label} refs={statement.refsA} first={1} />
            <Cited
              label={b.label}
              refs={statement.refsB}
              first={1 + statement.refsA.length}
            />
          </Stack>
        </Stack>
      ))}
    </Stack>
  );
}

Differences.propTypes = {
  statements: PropTypes.array.isRequired,
  a: PropTypes.object.isRequired,
  b: PropTypes.object.isRequired,
};

export default function CompareGroups({ run, unitPlural = "sessions" }) {
  const [all, setAll] = useState(false);
  const model = compareModel(run);
  if (!model) return null;
  const { a, b, rows, statements, alike } = model;
  const shown = all ? rows : rows.slice(0, SHOWN);
  const title = `${a.label} vs ${b.label}`;
  const split = run?.scope?.compare?.split?.lane;
  const about = SPLIT_WORDS[split]
    ? `What differs between the ${unitPlural} in either group, and each ` +
      `category's share of them, by ${SPLIT_WORDS[split]}: ${a.label} ` +
      `and ${b.label}. Half of the ${unitPlural} read come from each group.`
    : `Each category's share of the ${unitPlural} in either group, by the ` +
      `day each started: ${a.label} (${groupDays(a.window)}) and ` +
      `${b.label} (${groupDays(b.window)}).`;
  const missing = !a.n ? a.label : b.label;
  return (
    <Section
      data-testid="report-compare"
      title={
        <Stack component="span" direction="row" alignItems="center" gap={0.75}>
          {title}
          <Tooltip title={about} arrow>
            <Iconify
              icon="solar:info-circle-linear"
              width={13}
              aria-label="How the groups are compared"
              sx={{ color: "text.tertiary" }}
            />
          </Tooltip>
        </Stack>
      }
    >
      <Differences statements={statements} a={a} b={b} />
      {alike && (
        <Typography variant="s1" color="text.secondary" sx={{ mb: 2 }}>
          No difference of 5 points or more between the groups is larger than
          chance.
        </Typography>
      )}
      {!rows.length ? (
        <Typography variant="s1" color="text.secondary">
          {!a.n || !b.n
            ? `This run read no ${unitPlural} from ${missing}, so the groups can't be compared.`
            : "No category holds units from either group."}
        </Typography>
      ) : (
        <Table size="small" aria-label={title}>
          <TableHead>
            <TableRow sx={{ height: ROW_HEIGHT.default }}>
              <TableCell>Category</TableCell>
              <TableCell align="right">
                <GroupHead group={a} unitPlural={unitPlural} />
              </TableCell>
              <TableCell align="right">
                <GroupHead group={b} unitPlural={unitPlural} />
              </TableCell>
              <TableCell align="right">Difference</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {shown.map((row) => (
              <TableRow key={row.id} hover sx={{ height: ROW_HEIGHT.default }}>
                <TableCell>
                  <Typography variant="s1" noWrap>
                    {row.name}
                  </Typography>
                </TableCell>
                <TableCell align="right">
                  <Share share={row.shareA} count={row.a} of={a.n} />
                </TableCell>
                <TableCell align="right">
                  <Share share={row.shareB} count={row.b} of={b.n} />
                </TableCell>
                <TableCell align="right">
                  <Typography
                    variant="s1"
                    sx={{ ...NUMBER_SX, fontWeight: "fontWeightMedium" }}
                  >
                    {pointsText(row.delta)}
                  </Typography>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {rows.length > SHOWN && (
        <Typography
          component="button"
          type="button"
          variant="s1"
          color="text.secondary"
          onClick={() => setAll((value) => !value)}
          sx={{
            mt: 1,
            p: 0,
            border: 0,
            bgcolor: "transparent",
            cursor: "pointer",
            "&:hover": { color: "text.primary" },
          }}
        >
          {all ? `Show ${SHOWN}` : `Show all ${rows.length}`}
        </Typography>
      )}
    </Section>
  );
}

CompareGroups.propTypes = {
  run: PropTypes.object.isRequired,
  unitPlural: PropTypes.string,
};
