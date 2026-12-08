import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Checkbox, InputBase, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";

import { humanizeIdentifier } from "../humanizeKey";
import { erroredRunStats, scenarioStatus } from "./launchFormView";

const SOURCE_RUN_BLOCKED_CODES = new Set([
  "fix_source_errored",
  "fix_source_eval_only_failures",
  "fix_source_unjudged",
]);

const link = {
  typography: "s3",
  color: "text.secondary",
  cursor: "pointer",
  "&:hover": { color: "text.primary" },
};

function TextLink({ onClick, active, dim = false, children }) {
  return (
    <Typography
      component="button"
      type="button"
      onClick={onClick}
      aria-pressed={active === undefined ? undefined : active}
      sx={{
        ...link,
        border: 0,
        p: 0,
        bgcolor: "transparent",
        ...(active && { color: "text.primary", fontWeight: 600 }),
        ...(dim && { color: "text.disabled" }),
      }}
    >
      {children}
    </Typography>
  );
}
TextLink.propTypes = {
  onClick: PropTypes.func,
  active: PropTypes.bool,
  dim: PropTypes.bool,
  children: PropTypes.node,
};

// One list of scenarios to tick: search, All / None / Back to suggested, then
// a row per scenario with how it did in the run.
function ScenarioList({
  testId,
  title,
  note,
  items,
  chosen,
  suggested,
  onChange,
  emptyText,
}) {
  const [q, setQ] = useState("");
  const set = new Set(chosen);
  const query = q.trim().toLowerCase();
  const shown = items.filter((s) => {
    if (!query) return true;
    const label = humanizeIdentifier(s.name || s.key).toLowerCase();
    return (
      label.includes(query) ||
      String(s.name || "")
        .toLowerCase()
        .includes(query)
    );
  });
  const isSuggested =
    suggested.length === chosen.length && suggested.every((k) => set.has(k));
  const allOn = items.length > 0 && chosen.length === items.length;
  const noneOn = chosen.length === 0;
  const toggle = (key) =>
    onChange(set.has(key) ? chosen.filter((k) => k !== key) : [...chosen, key]);
  return (
    <Box data-testid={testId}>
      <Stack direction="row" alignItems="baseline" spacing={1} sx={{ mb: 0.5 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {title}
        </Typography>
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            flex: 1,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {`${chosen.length} of ${items.length}`}
        </Typography>
        {!isSuggested && (
          <TextLink onClick={() => onChange(suggested)}>
            Back to suggested
          </TextLink>
        )}
        <TextLink
          active={allOn}
          dim={noneOn}
          onClick={() => onChange(items.map((s) => s.key))}
        >
          All
        </TextLink>
        <TextLink active={noneOn} dim={allOn} onClick={() => onChange([])}>
          None
        </TextLink>
      </Stack>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.75 }}>
        {note}
      </Typography>
      <Box
        sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
      >
        {items.length > 8 && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{
              px: 1.25,
              height: 32,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Iconify
              icon="solar:magnifer-linear"
              width={14}
              sx={{ color: "text.disabled" }}
            />
            <InputBase
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search cases"
              inputProps={{ "aria-label": `Search ${title}` }}
              sx={{ typography: "s2", flex: 1 }}
            />
          </Stack>
        )}
        <Box sx={{ maxHeight: 248, overflowY: "auto" }}>
          {shown.map((s, i) => {
            const on = set.has(s.key);
            return (
              <Stack
                key={s.key}
                direction="row"
                alignItems="center"
                spacing={1}
                role="checkbox"
                aria-checked={on}
                aria-label={s.name}
                tabIndex={0}
                onClick={() => toggle(s.key)}
                onKeyDown={(e) => {
                  if (e.key === " " || e.key === "Enter") {
                    e.preventDefault();
                    toggle(s.key);
                  }
                }}
                sx={{
                  px: 1.25,
                  height: 32,
                  cursor: "pointer",
                  "&:hover": { bgcolor: "action.hover" },
                  ...(i > 0 && {
                    borderTop: "1px solid",
                    borderColor: "divider",
                  }),
                }}
              >
                <Checkbox
                  size="small"
                  checked={on}
                  tabIndex={-1}
                  disableRipple
                  inputProps={{ "aria-hidden": true }}
                  sx={{ p: 0 }}
                />
                <Typography
                  noWrap
                  sx={{ typography: "s2", flex: 1, minWidth: 0 }}
                >
                  {humanizeIdentifier(s.name || s.key)}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    flexShrink: 0,
                  }}
                >
                  {s.split === "test"
                    ? `${scenarioStatus(s.passed)} · Test split`
                    : scenarioStatus(s.passed)}
                </Typography>
              </Stack>
            );
          })}
          {!shown.length && (
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", px: 1.25, py: 1 }}
            >
              {items.length ? "No case matches." : emptyText}
            </Typography>
          )}
        </Box>
      </Box>
    </Box>
  );
}
ScenarioList.propTypes = {
  testId: PropTypes.string,
  title: PropTypes.string.isRequired,
  note: PropTypes.string,
  items: PropTypes.array.isRequired,
  chosen: PropTypes.array.isRequired,
  suggested: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  emptyText: PropTypes.string,
};

// The design's case picker on launch-options: a scenario with a failed
// sub-goal can be fixed; one that passed in the run can be protected, since
// the backend refuses any other. Never both.
export default function ScenarioPicker({
  options,
  targets,
  protectedKeys,
  onTargets,
  onProtected,
}) {
  const fixable = options.scenarios.filter((s) => s.failing_sub_goals.length);
  // A test-split case can't be must-pass: the epoch would learn from it.
  const protectable = options.scenarios.filter(
    (s) => s.passed === true && s.split !== "test" && !targets.includes(s.key),
  );
  const onLockedVersion = options.held_back_from === "locked_version";
  const { unmeasuredCount, allUnmeasured, hasUnmeasuredWithoutFailures } =
    erroredRunStats(options);
  const sourceBlockedMessage =
    options.blocked?.code &&
    SOURCE_RUN_BLOCKED_CODES.has(options.blocked.code) &&
    options.blocked.message
      ? options.blocked.message
      : null;
  const fixableEmptyText =
    sourceBlockedMessage ||
    (allUnmeasured
      ? `All ${unmeasuredCount} ${unmeasuredCount === 1 ? "scenario" : "scenarios"} in this run errored or could not be scored, so there are no failing cases to fix. Inspect the run and run it again.`
      : hasUnmeasuredWithoutFailures
        ? `${unmeasuredCount} ${unmeasuredCount === 1 ? "scenario" : "scenarios"} errored or could not be scored, and no scenario failed a check. Inspect the run and run it again before starting an epoch.`
        : "Nothing is failing, so there's nothing to fix.");
  return (
    <Stack spacing={2} sx={{ mt: 1.25 }}>
      <ScenarioList
        testId="cases-fix"
        title="Cases to fix"
        note={
          onLockedVersion
            ? "The failing cases this epoch works on. Those in the test split are held back to prove the change; it never sees them."
            : "The failing cases this epoch works on. Some are held back to prove the change; it never sees them."
        }
        items={fixable}
        chosen={targets}
        suggested={options.suggested.target_scenario_keys}
        onChange={(keys) => {
          onTargets(keys);
          onProtected(protectedKeys.filter((k) => !keys.includes(k)));
        }}
        emptyText={fixableEmptyText}
      />
      <ScenarioList
        testId="cases-protect"
        title="Cases to keep passing (must-pass)"
        note={
          onLockedVersion
            ? "Cases this epoch must not break. Suggested: every train-split case that passed in this run. Test-split cases can't be must-pass."
            : "Cases this epoch must not break. Suggested: every case that passed in this run."
        }
        items={protectable}
        chosen={protectedKeys}
        suggested={options.suggested.protected_scenario_keys.filter(
          (k) => !targets.includes(k),
        )}
        onChange={onProtected}
        emptyText="No case passed in this run, so there are no must-pass cases to pick."
      />
    </Stack>
  );
}

ScenarioPicker.propTypes = {
  options: PropTypes.object.isRequired,
  targets: PropTypes.array.isRequired,
  protectedKeys: PropTypes.array.isRequired,
  onTargets: PropTypes.func.isRequired,
  onProtected: PropTypes.func.isRequired,
};
