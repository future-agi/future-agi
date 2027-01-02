// IT-R2 G4 P4 · the prompt's variables, edited in place under the messages
// (single click, no full-screen overlay): one row per `{{name}}` with its
// value (row 1 of the variable data). A variable with no value reads
// `no value yet` in grey (never red). Values save on blur / Enter (and
// after a short pause while typing). Several rows of data (imported or
// added in the Variables drawer) keep the drawer one click away:
// `Row 1 of 3 · Edit all rows`.
import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, InputBase, Stack, Typography } from "@mui/material";
import { useEventCallback } from "@mui/material/utils";
import { usePromptWorkbenchContext } from "../WorkbenchContext";

const firstOf = (v) => (Array.isArray(v) ? v[0] : v);
const hasValue = (v) =>
  (Array.isArray(v) ? v : [v]).some((x) => x != null && String(x).trim());

function VariableRow({
  name,
  value,
  draft,
  onDraftChange,
  onCommit,
  disabled,
}) {
  const { pendingVariableCommits } = usePromptWorkbenchContext();
  const pending = useRef(null);
  const latest = useRef(value);
  // The draft can acquire its version between the paste and this timer.
  // Commit through the current render, including the latest sibling values.
  const commit = useEventCallback(() => {
    if (!pending.current) return;
    const { next, timer } = pending.current;
    clearTimeout(timer);
    pending.current = null;
    pendingVariableCommits?.delete(commit);
    if (next === value) return;
    latest.current = next;
    onCommit(next);
  });
  useLayoutEffect(() => {
    // This row's own save is not an outside change: keep a newer edit.
    if (value === latest.current) return;
    latest.current = value;
    // A drawer edit, import or reload supersedes an outstanding timer.
    clearTimeout(pending.current?.timer);
    pending.current = null;
    pendingVariableCommits?.delete(commit);
    onDraftChange(name);
  }, [commit, name, onDraftChange, pendingVariableCommits, value]);
  useEffect(
    () => () => {
      commit();
      onDraftChange(name);
    },
    [commit, name, onDraftChange],
  );
  const filled = String(draft).trim() !== "";
  return (
    <Stack direction="row" alignItems="center" gap={1} sx={{ minWidth: 0 }}>
      <Box
        component="span"
        title={filled ? `{{${name}}}` : `{{${name}}} has no value yet`}
        sx={{
          flexShrink: 0,
          px: 0.75,
          borderRadius: 0.5,
          typography: "s2",
          fontFamily: "ui-monospace, SFMono-Regular, monospace",
          color: filled ? "success.dark" : "text.secondary",
          bgcolor: filled ? "success.lighter" : "background.neutral",
          maxWidth: 220,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {`{{${name}}}`}
      </Box>
      <InputBase
        value={draft}
        disabled={disabled}
        placeholder="no value yet"
        inputProps={{
          "aria-label": `Value of ${name}`,
          "data-testid": `variable-value-${name}`,
        }}
        onChange={(e) => {
          const next = e.target.value;
          onDraftChange(name, next);
          clearTimeout(pending.current?.timer);
          pendingVariableCommits?.add(commit);
          pending.current = { next, timer: setTimeout(commit, 700) };
        }}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            commit();
          }
        }}
        sx={{
          flex: 1,
          minWidth: 0,
          typography: "s2",
          px: 1,
          height: 28,
          borderRadius: 0.5,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          "&.Mui-focused": { borderColor: "primary.main" },
          "& input::placeholder": { color: "text.disabled", opacity: 1 },
        }}
      />
    </Stack>
  );
}
VariableRow.propTypes = {
  name: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  draft: PropTypes.string.isRequired,
  onDraftChange: PropTypes.func.isRequired,
  onCommit: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

export default function VariableValuesInline({
  names,
  variableData,
  setVariableData,
  onOpenAll,
  disabled,
}) {
  const [drafts, setDrafts] = useState(() => new Map());
  const updateDraft = useCallback((name, value) => {
    setDrafts((current) => {
      if (current.get(name) === value) return current;
      const next = new Map(current);
      if (value === undefined) next.delete(name);
      else next.set(name, value);
      return next;
    });
  }, []);
  const set = useEventCallback((name, value) => {
    if (!names?.includes(name)) return;
    setVariableData((current) => {
      const next = { ...current };
      names.forEach((n) => {
        if (!(n in next)) next[n] = [""];
      });
      const col = Array.isArray(next[name]) ? [...next[name]] : [next[name]];
      col[0] = value;
      next[name] = col;
      return next;
    });
  });
  if (!names?.length) return null;
  const rows = Math.max(
    1,
    ...names.map((n) =>
      Array.isArray(variableData?.[n]) ? variableData[n].length : 1,
    ),
  );
  const missing = names.filter((name) => {
    const values = variableData?.[name];
    if (!drafts.has(name)) return !hasValue(values);
    // An inline draft replaces row one only; other rows still count.
    return (
      !hasValue(drafts.get(name)) &&
      !(Array.isArray(values) && hasValue(values.slice(1)))
    );
  }).length;
  return (
    <Stack
      gap={0.75}
      data-testid="prompt-variables-line"
      sx={{
        mt: 1.25,
        p: 1.25,
        borderRadius: 0.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.default",
      }}
    >
      <Stack direction="row" alignItems="baseline" gap={1}>
        <Typography typography="s2" fontWeight="fontWeightMedium">
          Variables
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={{ flex: 1 }}>
          {missing
            ? `${missing} without a value · the run leaves ${missing > 1 ? "them" : "it"} blank`
            : rows > 1
              ? `Row 1 of ${rows}`
              : "Values used when you run"}
        </Typography>
        {onOpenAll ? (
          <Box
            component="button"
            type="button"
            onClick={onOpenAll}
            sx={{
              all: "unset",
              cursor: "pointer",
              typography: "s3",
              color: "primary.main",
              "&:hover": { textDecoration: "underline" },
              "&:focus-visible": { outline: "2px solid" },
            }}
          >
            {rows > 1 ? "Edit all rows" : "Add rows or import"}
          </Box>
        ) : null}
      </Stack>
      {names.map((name) => {
        const value = String(firstOf(variableData?.[name]) ?? "");
        return (
          <VariableRow
            key={name}
            name={name}
            value={value}
            draft={drafts.get(name) ?? value}
            onDraftChange={updateDraft}
            onCommit={(v) => set(name, v)}
            disabled={disabled}
          />
        );
      })}
    </Stack>
  );
}

VariableValuesInline.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string),
  variableData: PropTypes.object,
  setVariableData: PropTypes.func.isRequired,
  onOpenAll: PropTypes.func,
  disabled: PropTypes.bool,
};
