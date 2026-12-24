import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { typedNamesOf, variableState } from "../lib/settingsForm";
import ValueField from "./ValueField";

const NOTE = {
  kept: "keeps its value",
  removed: "will be removed",
  typed: "gets the value you added below",
};

function VariableRow({ variable, state, keepsEnv, problem, onChange }) {
  const [visible, setVisible] = useState(false);
  const { name, value, leftover } = variable;
  const set = (choice, next = "") =>
    onChange({ ...variable, choice, value: next });
  const typing = state === "changed" || state === "missing";
  const action = (label, text, onClick) => (
    <Button size="small" color="inherit" aria-label={label} onClick={onClick}>
      {text}
    </Button>
  );
  return (
    <Box
      data-testid={`existing-variable-${name}`}
      data-state={state}
      sx={{
        display: "flex",
        gap: 1,
        alignItems: typing ? "flex-start" : "center",
        flexWrap: { xs: "wrap", sm: "nowrap" },
        minHeight: 40,
      }}
    >
      <Typography
        typography="s1"
        sx={{
          flex: { xs: "1 1 100%", sm: "0 0 38%" },
          minWidth: 0,
          overflowWrap: "anywhere",
          fontFamily: "monospace",
          pt: typing ? 1.25 : 0,
          textDecoration: state === "removed" ? "line-through" : "none",
        }}
      >
        {name}
      </Typography>
      {typing ? (
        <ValueField
          label={`Value of ${name}`}
          subject={`the value of ${name}`}
          value={value}
          placeholder={keepsEnv ? "new value" : "its value"}
          problem={problem}
          visible={visible}
          onToggleVisible={() => setVisible((shown) => !shown)}
          onChange={(next) => set("change", next)}
        />
      ) : (
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography typography="s2" color="text.secondary">
            {state === "removed" && leftover
              ? "was added by this form and will be removed; undo this if your project reads it"
              : NOTE[state]}
          </Typography>
          {problem && (
            <Typography typography="s2" color="error.main" role="alert">
              {problem}
            </Typography>
          )}
        </Box>
      )}
      <Box sx={{ display: "flex", flexShrink: 0, pt: typing ? 0.5 : 0 }}>
        {state === "kept" &&
          action(`Change ${name}`, "Change", () => set("change"))}
        {state === "changed" &&
          keepsEnv &&
          action(`Keep the old value of ${name}`, "Keep old value", () =>
            set(null),
          )}
        {(typing || state === "kept") &&
          action(`Remove ${name}`, "Remove", () => set("remove"))}
        {state === "removed" &&
          action(`Undo removing ${name}`, "Undo", () => set(null))}
      </Box>
    </Box>
  );
}

VariableRow.propTypes = {
  variable: PropTypes.object.isRequired,
  state: PropTypes.string.isRequired,
  keepsEnv: PropTypes.bool.isRequired,
  problem: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

/**
 * The variables the deployment runs with now, by name: EE shows no value, so
 * neither does the page. On an engine that can keep them each one stays unless
 * the person changes or removes it. An older engine drops every variable the
 * request leaves out, so there the page says which ones and asks for a value or
 * a removal; until each has one, Deploy stays off.
 */
export default function ExistingVariables({
  base,
  variables,
  rows,
  problems,
  onChange,
}) {
  if (variables.length === 0) return null;
  const typedNames = typedNamesOf(rows);
  const states = variables.map((variable) =>
    variableState(variable, { keepsEnv: base.keepsEnv, typedNames }),
  );
  // Those the older engine would drop without a word, asked for or answered.
  const lost = base.keepsEnv
    ? []
    : variables.filter((variable) => !variable.leftover).map((v) => v.name);
  return (
    <Box
      data-testid="existing-variables"
      sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
    >
      {lost.length > 0 && (
        <Alert severity="warning" data-testid="variables-not-kept">
          This server can&apos;t carry variable values over to a new version.
          Without a value typed here, {base.name} loses {lost.join(", ")}. Type{" "}
          {lost.length === 1 ? "its value" : "each value"} again, or remove what
          you no longer need.
          {base.envGroups > 0 &&
            " Shared variable groups have to be linked to the new version again."}
        </Alert>
      )}
      {variables.map((variable, index) => (
        <VariableRow
          key={variable.name}
          variable={variable}
          state={states[index]}
          keepsEnv={base.keepsEnv}
          problem={problems[variable.name]}
          onChange={(next) =>
            onChange(variables.map((item, i) => (i === index ? next : item)))
          }
        />
      ))}
    </Box>
  );
}

ExistingVariables.propTypes = {
  base: PropTypes.object,
  variables: PropTypes.array.isRequired,
  rows: PropTypes.array.isRequired,
  problems: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};
