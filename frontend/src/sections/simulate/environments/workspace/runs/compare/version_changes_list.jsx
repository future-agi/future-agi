import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { Box, Skeleton, Stack, Typography } from "@mui/material";

import { compareRunsQueryOptions } from "src/api/simulate-environments/compareRuns";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { COMPARE_COPY, VERSIONS_COPY } from "../../workspace.constants";
import { SCENARIO_RESULT_META } from "../runs.constants";
import { compareRunName } from "./compareCells";

const COPY = COMPARE_COPY.versions;
const { diff: WORDS } = VERSIONS_COPY;
const MONO = { fontFamily: "ui-monospace, Menlo, monospace" };
const KINDS = [
  ["added", WORDS.added, "success"],
  ["removed", WORDS.removed, "danger"],
  ["changed", WORDS.changed, "warning"],
];

const list = (value) => (Array.isArray(value) ? value : []);
// A changed actor comes as {id, name}; everything else as its name.
const nameOf = (one) =>
  one && typeof one === "object" ? String(one.name || one.id) : String(one);
// A field the copy doesn't name yet still reads as words.
const fieldWord = (field) =>
  WORDS.scenarioFields[field] ||
  String(field)
    .replace(/_/g, " ")
    .replace(/^./, (c) => c.toUpperCase());

// Hairline rows in one flat, outlined block.
function Rows({ children, ...other }) {
  return (
    <Box
      {...other}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 0.75,
        overflow: "hidden",
        "& > * + *": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      {children}
    </Box>
  );
}
Rows.propTypes = { children: PropTypes.node };

// One changed thing: what kind it is, its name, and what happened to it.
function ChangeRow({ icon, kind, badge, children }) {
  return (
    <Stack direction="row" spacing={1.25} sx={{ px: 1.5, py: 1.25 }}>
      <Iconify
        icon={icon}
        width={16}
        sx={{ color: "text.secondary", flexShrink: 0, mt: 0.25 }}
      />
      <Stack spacing={0.5} sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {kind}
        </Typography>
        {children}
      </Stack>
      {badge}
    </Stack>
  );
}
ChangeRow.propTypes = {
  icon: PropTypes.string.isRequired,
  kind: PropTypes.string.isRequired,
  badge: PropTypes.node,
  children: PropTypes.node,
};

const nameRows = (icon, kind, change, mono = false) =>
  KINDS.flatMap(([key, word, role]) =>
    list(change?.[key]).map((one) => (
      <ChangeRow
        // Two actors can share a name.
        key={`${kind}:${key}:${one?.id ?? nameOf(one)}`}
        icon={icon}
        kind={kind}
        badge={<StatusBadge role={role} label={word} dot={false} size="sm" />}
      >
        <Typography
          sx={{
            typography: "s1",
            overflowWrap: "anywhere",
            ...(mono && MONO),
          }}
        >
          {nameOf(one)}
        </Typography>
      </ChangeRow>
    )),
  );

// One wording, before or after, on its own tint and marked − or +.
function WordingLine({ sign, text }) {
  const removed = sign === "−";
  const role = removed ? "danger" : "success";
  return (
    <Stack
      component={removed ? "del" : "ins"}
      direction="row"
      spacing={1}
      sx={{
        px: 1,
        py: 0.75,
        bgcolor: `status.${role}.bg`,
        color: "text.primary",
        textDecoration: "none",
      }}
    >
      <Typography
        component="span"
        aria-hidden
        sx={{ typography: "s1", color: `status.${role}.fg`, fontWeight: 600 }}
      >
        {sign}
      </Typography>
      <Typography
        component="span"
        sx={{ typography: "s1", minWidth: 0, overflowWrap: "anywhere" }}
      >
        {text}
      </Typography>
    </Stack>
  );
}
WordingLine.propTypes = {
  sign: PropTypes.string.isRequired,
  text: PropTypes.string.isRequired,
};

// Rules and use cases are sentences: the old wording above the new.
const wordingRows = (icon, kind, change) => {
  const removed = list(change?.removed).map(nameOf);
  const added = list(change?.added).map(nameOf);
  if (!removed.length && !added.length) return [];
  return [
    <ChangeRow key={kind} icon={icon} kind={kind}>
      <Box sx={{ borderRadius: 0.5, overflow: "hidden" }}>
        {removed.map((text) => (
          <WordingLine key={`−${text}`} sign="−" text={text} />
        ))}
        {added.map((text) => (
          <WordingLine key={`+${text}`} sign="+" text={text} />
        ))}
      </Box>
    </ChangeRow>,
  ];
};

const note = (key, text) => (
  <Typography
    key={key}
    sx={{ px: 1.5, py: 1.25, typography: "s3", color: "text.secondary" }}
  >
    {text}
  </Typography>
);

function EnvironmentChanges({ diff }) {
  const contract = diff.contract ?? {};
  const { modality } = contract;
  return (
    <Rows>
      {nameRows("solar:sledgehammer-linear", WORDS.tools, contract.tools, true)}
      {wordingRows("solar:shield-check-linear", WORDS.rules, contract.rules)}
      {wordingRows(
        "solar:clipboard-text-linear",
        WORDS.useCases,
        contract.use_cases,
      )}
      {nameRows("solar:settings-minimalistic-linear", WORDS.fields, {
        changed: contract.fields,
      })}
      {modality && (
        <ChangeRow icon="solar:tuning-2-linear" kind={WORDS.modality}>
          <Typography sx={{ typography: "s1" }}>
            {`${modality.from ?? "—"} → ${modality.to ?? "—"}`}
          </Typography>
        </ChangeRow>
      )}
      {nameRows("solar:target-linear", WORDS.subGoals, diff.sub_goals)}
      {diff.actors === null
        ? note("actors", WORDS.actorsUnknown)
        : nameRows(
            "solar:users-group-rounded-linear",
            WORDS.actors,
            diff.actors,
          )}
      {diff.files === null
        ? note("files", WORDS.filesUnknown)
        : nameRows("solar:document-text-linear", WORDS.files, diff.files, true)}
    </Rows>
  );
}
EnvironmentChanges.propTypes = { diff: PropTypes.object.isRequired };

const COLUMNS = {
  display: "grid",
  gridTemplateColumns: {
    xs: "minmax(0, 1fr) 72px 72px",
    sm: "minmax(0, 1fr) 88px 88px",
  },
  columnGap: 1.5,
  alignItems: "center",
  px: 1.5,
};

// The most the endpoint sends at once, scenarios whose result moved first.
const ALL_SCENARIOS = { pageSize: 100, groupBy: "" };

// What happened to each scenario, and its result in both runs. The page behind
// may be filtered or on another page, so these are asked for on their own. One
// that isn't among them shows its key and no result.
function ScenarioChanges({ envId, diff, run, baseline }) {
  const { data, isPending, errorUpdateCount } = useQuery({
    ...compareRunsQueryOptions(envId, [baseline.id, run.id], ALL_SCENARIOS),
    // Another pair's results would read as this one having none.
    placeholderData: undefined,
  });
  // Once it has failed, asking again keeps the keys up instead of flashing
  // placeholders every few seconds while a run is graded.
  const isLoading = isPending && !errorUpdateCount;
  const byKey = new Map(
    (data?.rows ?? []).map((row) => [row.scenarioKey, row]),
  );
  const items = [
    ...list(diff.added).map((key) => [String(key), WORDS.added]),
    // Added again after an earlier version dropped them.
    ...list(diff.restored).map((key) => [String(key), COPY.restored]),
    ...list(diff.removed).map((one) => [
      String(one?.key ?? one),
      [WORDS.removed, one?.reason].filter(Boolean).join(" · "),
    ]),
    ...Object.entries(diff.changed ?? {}).map(([key, fields]) => [
      key,
      COPY.fieldsChanged(list(fields).map(fieldWord)),
    ]),
  ];
  const result = (key, of) => {
    if (isLoading) return <Skeleton width={48} />;
    const status = byKey.get(key)?.results?.[of.id]?.result;
    return status ? (
      <StatusBadge
        status={status}
        role={SCENARIO_RESULT_META[status]?.role}
        label={SCENARIO_RESULT_META[status]?.label}
        size="sm"
      />
    ) : (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        –
      </Typography>
    );
  };
  return (
    <Rows role="table" aria-label={COPY.pieces.suite} aria-busy={isLoading}>
      <Box
        role="row"
        sx={{
          ...COLUMNS,
          py: 0.75,
          typography: "s3",
          color: "text.secondary",
          bgcolor: "action.hover",
        }}
      >
        <span role="columnheader">{COPY.scenario}</span>
        {[baseline, run].map((of) => (
          <Typography
            key={of.id}
            role="columnheader"
            noWrap
            title={compareRunName(of)}
            sx={{ typography: "s3" }}
          >
            {compareRunName(of)}
          </Typography>
        ))}
      </Box>
      {items.map(([key, what]) => (
        <Box key={key} role="row" sx={{ ...COLUMNS, py: 1 }}>
          <Stack role="cell" spacing={0.25} sx={{ minWidth: 0 }}>
            <Typography
              sx={{
                typography: "s1",
                fontWeight: 500,
                overflowWrap: "anywhere",
              }}
            >
              {isLoading ? (
                <Skeleton width="60%" />
              ) : (
                byKey.get(key)?.scenario ?? key
              )}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {what}
            </Typography>
          </Stack>
          {[baseline, run].map((of) => (
            <Box key={of.id} role="cell" sx={{ minWidth: 0 }}>
              {result(key, of)}
            </Box>
          ))}
        </Box>
      ))}
    </Rows>
  );
}
ScenarioChanges.propTypes = {
  diff: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  baseline: PropTypes.object.isRequired,
  envId: PropTypes.string.isRequired,
};

/** One piece's changes between two compared runs, as rows to scan. */
export default function VersionChangesList({ piece, ...props }) {
  return piece === "suite" ? (
    <ScenarioChanges {...props} />
  ) : (
    <EnvironmentChanges diff={props.diff} />
  );
}
VersionChangesList.propTypes = {
  piece: PropTypes.oneOf(["environment", "suite"]).isRequired,
  diff: PropTypes.object.isRequired,
};
