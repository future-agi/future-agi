import React, { useCallback, useEffect, useId, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { errorStatus } from "src/sections/projects/requestErrors";
import { forkChartModel } from "./ForkChart";
import SplitPicker from "./SplitPicker";
import {
  SERVICE_SPLIT,
  changeIsWorse,
  formatAmount,
  formatValue,
  formatWhen,
  isAccessRefusal,
  isFinalError,
  keptWhereModel,
  ownSplitKeys,
  pickedWhereModel,
  segmentWord,
  splitErrorText,
  splitRequest,
  useWhySplit,
  whyKeys,
} from "./whyApi";

// Where in the traffic the change sits: the saved split by service, its
// answer in numbers ("checkout −37 · overall −31", or "Even across
// services"), and up to four rows, each a dumbbell on one shared scale
// (hollow dot before, filled dot after, as the line above them says) and the
// row's change. Only the worst row of an uneven split carries colour. The
// full name, the before and after values and the counts sit in each row's
// tooltip; each row is
// named by its value and its change, for the keyboard and screen readers.
// "Split by: Auto" on the right picks another key: the page reads that
// split once, over the same windows, and draws it instead; Auto goes back
// to the saved one.

const DOT = 10;
// A picked split with no values to show on either side.
const NO_ROWS = "No values in these windows";
// A picked split with nothing to compare: a window had no traffic to read.
const NOT_ENOUGH = "Not enough data to compare these windows";
const OWN_KEY = "Already drawn on the chart";
// The change's own attribute, when the chart draws no comparison for it.
const OWN_KEY_UNDRAWN = "Can't split by the change's own attribute";
// The project, or Insights, refused to this person: no live split is read.
const REFUSED = "Can't read splits in this project";
// Every split read's cache key starts with this.
const SPLIT_KEYS = whyKeys.split(null).slice(0, 2);

// The worst row's colour: the failure colour for a change for the worse,
// the success colour for the better, none when the metric has no better
// side.
const hotColor = (worse) =>
  worse === true
    ? "status.danger.solid"
    : worse === false
      ? "status.success.solid"
      : "text.primary";

/** The shared scale of the rows' before and after values. */
function scaleOf(rows, unit) {
  const values = rows
    .flatMap((row) => [row.before, row.after])
    .filter((value) => value !== null);
  if (!values.length) return null;
  let lo = Math.min(...values);
  let hi = Math.max(...values);
  const pad = (hi - lo) * 0.08 || 1;
  lo -= pad;
  hi += pad;
  if (unit === "%") {
    lo = Math.max(0, lo);
    hi = Math.min(100, hi);
  }
  return (value) => ((value - lo) / (hi - lo || 1)) * 100;
}

function rowTip(row, unit) {
  const values =
    row.before !== null && row.after !== null
      ? `${formatValue(row.before, unit)} → ${formatValue(row.after, unit)}`
      : row.after !== null
        ? `${formatValue(row.after, unit)}, new`
        : row.before !== null
          ? `${formatValue(row.before, unit)}, gone`
          : "";
  const n =
    row.n !== null ? `${row.n.toLocaleString("en-US")} counted after` : "";
  const range =
    row.range !== null ? `likely range ±${formatAmount(row.range, unit)}` : "";
  // The name first: a long one is cut short in the row.
  return [row.label, values, n, range].filter(Boolean).join(" · ");
}

// The two dots: hollow before, filled after.
const DOT_SX = { width: DOT, height: DOT, borderRadius: "50%" };
const hollow = (color) => ({
  ...DOT_SX,
  border: "1.5px solid",
  borderColor: color,
  bgcolor: "background.paper",
});
const filled = (color) => ({ ...DOT_SX, bgcolor: color });

/** What the dots of the rows below it are. */
function DotLegend() {
  return (
    <Stack
      direction="row"
      gap={1.5}
      data-testid="why-where-legend"
      sx={{ mb: 0.5, color: "text.secondary" }}
    >
      {[
        ["Before", hollow],
        ["After", filled],
      ].map(([name, dot]) => (
        <Stack key={name} direction="row" alignItems="center" gap={0.5}>
          <Box aria-hidden sx={dot("text.secondary")} />
          <Typography variant="s3">{name}</Typography>
        </Stack>
      ))}
    </Stack>
  );
}

function Dumbbell({ row, x, color }) {
  const at = (value) => ({
    position: "absolute",
    top: 1,
    left: `${x(value)}%`,
    transform: "translateX(-50%)",
  });
  const both = row.before !== null && row.after !== null;
  const from = both ? Math.min(x(row.before), x(row.after)) : 0;
  const to = both ? Math.max(x(row.before), x(row.after)) : 0;
  return (
    <Box
      aria-hidden
      sx={{ position: "relative", flex: 1, minWidth: 40, height: 12 }}
    >
      {both && (
        <Box
          sx={{
            position: "absolute",
            top: 5,
            height: 2,
            left: `${from}%`,
            width: `${to - from}%`,
            bgcolor: row.worst ? color : "text.disabled",
          }}
        />
      )}
      {row.before !== null && (
        <Box sx={{ ...at(row.before), ...hollow(color) }} />
      )}
      {row.after !== null && (
        <Box sx={{ ...at(row.after), ...filled(color) }} />
      )}
    </Box>
  );
}

Dumbbell.propTypes = {
  row: PropTypes.object.isRequired,
  x: PropTypes.func.isRequired,
  color: PropTypes.string.isRequired,
};

/** The section: its title, the answer, the control on the right, the body. */
function Shell({ title, answer = null, actions = null, children = null }) {
  return (
    <Section
      component="section"
      aria-label={title}
      data-testid="why-where"
      title={title}
      description={
        answer ? (
          <Box component="span" data-testid="why-where-answer">
            {answer}
          </Box>
        ) : null
      }
      actions={actions}
      sx={{ mt: 3 }}
    >
      {children}
    </Section>
  );
}

Shell.propTypes = {
  title: PropTypes.string.isRequired,
  answer: PropTypes.string,
  actions: PropTypes.node,
  children: PropTypes.node,
};

/** A split's rows, one dumbbell each on one shared scale. */
function Rows({ model, request = null }) {
  const x = scaleOf(model.rows, model.unit);
  if (!x || !model.rows.length) return null;
  const list = (
    <Stack role="list" aria-label={model.title}>
      {model.rows.map((row) => {
        // The worst row's colour is its own change, read for the metric: the
        // row that moved most can have risen while the whole number dropped.
        // A gap that is no real change has none, and its figures are grey.
        const hot = model.grey
          ? "text.secondary"
          : hotColor(changeIsWorse(request, row.change));
        const color = row.worst ? hot : "text.secondary";
        return (
          <Tooltip
            key={row.key}
            title={rowTip(row, model.unit)}
            describeChild
            arrow
          >
            <Stack
              role="listitem"
              tabIndex={0}
              // A list item takes no name from its text, so it is named
              // here; the tooltip describes it.
              aria-label={`${row.label}, ${row.changeText}`}
              direction="row"
              alignItems="center"
              gap={1.5}
              data-testid="why-where-row"
              data-worst={row.worst ? "true" : undefined}
              sx={{
                minHeight: 28,
                borderRadius: "4px",
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: 2,
                },
              }}
            >
              <Typography
                variant="s1"
                noWrap
                sx={{ width: "min(38%, 160px)", minWidth: 0 }}
              >
                {row.label}
              </Typography>
              <Dumbbell row={row} x={x} color={color} />
              <Typography
                variant="s1"
                sx={{
                  width: 56,
                  flexShrink: 0,
                  textAlign: "right",
                  fontVariantNumeric: "tabular-nums",
                  fontWeight: row.worst ? 500 : 400,
                  color: row.worst || model.grey ? hot : "text.primary",
                }}
              >
                {row.changeText}
              </Typography>
            </Stack>
          </Tooltip>
        );
      })}
    </Stack>
  );
  return (
    <>
      <DotLegend />
      {list}
    </>
  );
}

Rows.propTypes = {
  model: PropTypes.shape({
    title: PropTypes.string.isRequired,
    rows: PropTypes.array.isRequired,
    unit: PropTypes.string,
    grey: PropTypes.bool,
  }).isRequired,
  /** The explanation's request, whose metric says which way is worse. */
  request: PropTypes.object,
};

// When a picked split was read: it is a live read over the saved windows,
// not part of the saved figures, so it says so, also when it is read again
// from the cache.
function LiveNote({ at }) {
  const when = at ? formatWhen(new Date(at).toISOString()) : "";
  if (!when) return null;
  return (
    <Typography
      variant="s3"
      component="p"
      data-testid="why-where-live"
      sx={{ color: "text.tertiary", mt: 1 }}
    >
      {`Read live ${when}`}
    </Typography>
  );
}

LiveNote.propTypes = { at: PropTypes.number };

// The answer and the body for a picked key: its rows once read, a skeleton
// while it loads, and what failed, with a retry where one can help. A split
// read has its own title: it may have risen where the saved one dropped.
function pickedView({ query, explanation, pick }) {
  if (query.isError) {
    const retry = !isFinalError(errorStatus(query.error));
    return {
      answer: splitErrorText(query.error),
      body: retry ? (
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
          disabled={query.isFetching}
          onClick={() => query.refetch()}
        >
          Retry
        </Button>
      ) : null,
    };
  }
  if (query.isPending) {
    return {
      answer: null,
      body: (
        <ContentSkeleton
          rows={4}
          label={`Loading the split by ${segmentWord(pick)}`}
        />
      ),
    };
  }
  // No row on either side: nothing to compare (a window had no traffic), or
  // the key has no value in either window (every row is "Not set"). A
  // "Not set" row beside real values stays.
  const segments = (
    Array.isArray(query.data?.segments) ? query.data.segments : []
  ).filter((row) => row && typeof row === "object" && row.kind !== "other");
  if (!segments.some((row) => row.kind !== "not_set")) {
    return { answer: segments.length ? NO_ROWS : NOT_ENOUGH, body: null };
  }
  const picked = pickedWhereModel(explanation?.result, pick, query.data);
  if (!picked) return { answer: NOT_ENOUGH, body: null };
  return {
    title: picked.title,
    answer: picked.answer,
    body: (
      <>
        <Rows model={picked} request={explanation?.request} />
        <LiveNote at={query.dataUpdatedAt} />
      </>
    ),
  };
}

// "Split by: Auto ▾" over the splits the run itself kept (a topic's
// explanation: its attributes, scored by how unevenly the change sits
// across them). Picking one draws it from the snapshot, with no read;
// picking the one drawn says so.
function KeptSplitPicker({ options, auto, value, onPick }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const menuId = useId();
  const shown = value ?? auto;
  const choose = (key) => {
    setAnchorEl(null);
    if (key === shown) {
      enqueueSnackbar(`Already split by ${segmentWord(key)}`, {
        variant: "info",
      });
      return;
    }
    onPick(key === auto ? null : key);
  };
  return (
    <>
      <Tooltip title={`Auto: by ${segmentWord(auto)}`} describeChild>
        <Button
          size="small"
          color="inherit"
          aria-haspopup="menu"
          aria-controls={anchorEl ? menuId : undefined}
          aria-expanded={Boolean(anchorEl)}
          data-testid="why-where-kept-picker"
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
          onClick={(event) => setAnchorEl(event.currentTarget)}
        >
          {`Split by: ${value ? segmentWord(value) : "Auto"}`}
        </Button>
      </Tooltip>
      <Menu
        id={menuId}
        anchorEl={anchorEl}
        open={Boolean(anchorEl)}
        onClose={() => setAnchorEl(null)}
        MenuListProps={{ dense: true }}
      >
        {options.map((key) => (
          <MenuItem
            key={key}
            selected={key === shown}
            onClick={() => choose(key)}
          >
            {key === auto ? `Auto (${segmentWord(key)})` : segmentWord(key)}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

KeptSplitPicker.propTypes = {
  options: PropTypes.arrayOf(PropTypes.string).isRequired,
  auto: PropTypes.string.isRequired,
  value: PropTypes.string,
  onPick: PropTypes.func.isRequired,
};

// "3 more splits: even": the other attributes the run scored with no value
// that stands out, so the reader knows they were looked at ("no clear gap"
// where their values did not move alike either). As the design's line does,
// it opens to name each one ("channel: even").
function MoreEven({ count, names = [], word = "even" }) {
  const [open, setOpen] = useState(false);
  const listId = useId();
  if (!count) return null;
  const line = `${count} more split${count === 1 ? "" : "s"}: ${word}`;
  if (!names.length) {
    return (
      <Typography
        variant="s3"
        component="p"
        data-testid="why-where-more-even"
        sx={{ color: "text.tertiary", mt: 1 }}
      >
        {line}
      </Typography>
    );
  }
  return (
    <Box sx={{ mt: 1 }}>
      <Button
        size="small"
        color="inherit"
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => setOpen((was) => !was)}
        startIcon={
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={13}
            sx={{
              transform: open ? "rotate(180deg)" : "none",
              transition: "transform 0.15s",
            }}
          />
        }
        data-testid="why-where-more-even"
        sx={{ color: "text.tertiary", px: 0.5 }}
      >
        {line}
      </Button>
      {open && (
        <Box
          component="ul"
          id={listId}
          data-testid="why-where-even-list"
          sx={{ m: 0, mt: 0.5, pl: 3.5, color: "text.secondary" }}
        >
          {names.map((name) => (
            <Typography key={name} component="li" variant="s3">
              {name}: {word}
            </Typography>
          ))}
        </Box>
      )}
    </Box>
  );
}

MoreEven.propTypes = {
  count: PropTypes.number,
  names: PropTypes.arrayOf(PropTypes.string),
  word: PropTypes.string,
};

// The section once there is a saved split to show. The picker stays in
// place whatever is picked, so the focus returns to it after a pick.
function WhereSection({ model, explanation, projectId }) {
  const queryClient = useQueryClient();
  // The key picked in "Split by", or null for Auto: the saved split.
  const [pick, setPick] = useState(null);
  // A split the run kept, picked in the topic's "Split by".
  const [kept, setKept] = useState(null);
  const pickable = Boolean(splitRequest(explanation, projectId, SERVICE_SPLIT));
  // Set once the project, or Insights, is refused to this person: nothing is
  // read again, and no split read before is kept or shown.
  const [refused, setRefused] = useState(false);
  const query = useWhySplit(
    explanation,
    projectId,
    pickable && !refused ? pick : null,
  );
  const refuse = useCallback(() => {
    queryClient.removeQueries({
      queryKey: SPLIT_KEYS,
      predicate: (cached) => cached.queryKey[2]?.project_id === projectId,
    });
    setRefused(true);
  }, [queryClient, projectId]);
  // A split refused for the project, not for one missing eval: every split
  // of that project goes, with the picker.
  const splitRefused =
    pick !== null && query.isError && isAccessRefusal(query.error);
  useEffect(() => {
    if (splitRefused) refuse();
  }, [splitRefused, refuse]);
  // The attribute list refused: its cached pages go too.
  const catalogRefused = useCallback(
    (catalogKey) => {
      if (catalogKey) {
        queryClient.removeQueries({ queryKey: catalogKey, exact: true });
      }
      refuse();
    },
    [queryClient, refuse],
  );
  if (refused || splitRefused) {
    return <Shell title={model.title} answer={REFUSED} />;
  }
  // Whether the fork chart draws the leading change's comparison.
  const drawn = (forkChartModel(explanation?.result)?.forkLines ?? []).length;
  // The key Auto stands for, listed once, as Auto: the saved one.
  const drawnKey = model.key ?? null;
  const rowless = model.rows.length === 0;
  const choose = (key) => {
    // The saved key is Auto only when its saved split has rows to show.
    const saved = key === model.key && !rowless;
    const shown = pick ?? model.key;
    const again = (key ?? model.key) === shown;
    if (again && pick === null && rowless) {
      // Auto again on a saved split with no rows: one that had no values
      // says so, as nothing can redraw; one that could not be read is
      // read again.
      if (model.reason === "no_segments") {
        enqueueSnackbar(model.answer, { variant: "info" });
      } else setPick(model.key);
    } else if (again) {
      // Picking the split already drawn says so, as the topic's picker does.
      enqueueSnackbar(`Already split by ${segmentWord(shown) || shown}`, {
        variant: "info",
      });
    } else if (key === null || saved) setPick(null);
    else if (ownSplitKeys(explanation?.result).includes(key)) {
      // A split by the change's own attribute would only draw the change
      // again: the chart already does, when it draws its comparison.
      const said = drawn > 0 ? OWN_KEY : OWN_KEY_UNDRAWN;
      enqueueSnackbar(said, { variant: "info" });
    } else setPick(key);
  };
  let actions = null;
  if (pickable) {
    actions = (
      <SplitPicker
        projectId={projectId}
        value={pick}
        autoWord={model.by}
        drawnKey={drawnKey}
        onPick={choose}
        onRefused={catalogRefused}
      />
    );
  } else if (model.options?.length > 1) {
    // The splits the run kept: picked from the snapshot, with no read.
    actions = (
      <KeptSplitPicker
        options={model.options}
        auto={model.key}
        value={kept}
        onPick={setKept}
      />
    );
  } else if (model.by) {
    // Without a split to read, the saved key stays a plain label.
    actions = (
      <Typography variant="s3" sx={{ color: "text.tertiary" }}>
        {`By ${model.by}`}
      </Typography>
    );
  }
  const keptModel = kept ? keptWhereModel(explanation?.result, kept) : null;
  // A picked split names its own title, from its own change; Auto names the
  // saved one's.
  const { title, answer, body } =
    pickable && pick !== null
      ? pickedView({ query, explanation, pick })
      : keptModel
        ? {
            title: keptModel.title,
            answer: keptModel.answer,
            body: <Rows model={keptModel} request={explanation?.request} />,
          }
        : {
            answer: model.answer,
            body: (
              <>
                <Rows model={model} request={explanation?.request} />
                <MoreEven
                  count={model.moreEven}
                  names={model.evenSplits}
                  word={model.evenWord}
                />
              </>
            ),
          };
  return (
    <Shell title={title ?? model.title} answer={answer} actions={actions}>
      {body}
    </Shell>
  );
}

WhereSection.propTypes = {
  model: PropTypes.object.isRequired,
  explanation: PropTypes.object,
  projectId: PropTypes.string,
};

export default function WhereItDropped({
  model,
  explanation = null,
  projectId = null,
}) {
  if (!model) return null;
  return (
    <WhereSection
      model={model}
      explanation={explanation}
      projectId={projectId}
    />
  );
}

WhereItDropped.propTypes = {
  /** whereModel(result), or null to show nothing. */
  model: PropTypes.shape({
    title: PropTypes.string.isRequired,
    key: PropTypes.string,
    by: PropTypes.string,
    answer: PropTypes.string.isRequired,
    rows: PropTypes.array.isRequired,
    unit: PropTypes.string,
  }),
  /** The explanation, whose windows a picked split is read over. */
  explanation: PropTypes.object,
  /** The project a picked split is read in. */
  projectId: PropTypes.string,
};
