import React from "react";
import PropTypes from "prop-types";
import { Button, Head, Ic } from "src/sections/auth/signal/parts";
import { LAUNCH_MODES, MODE_NOTE } from "./constants";

export default function LaunchModeStep({ value, onChange, onContinue }) {
  const icon = (id) => (id === "live" ? Ic.rocket(16) : Ic.flask(16));
  return (
    <>
      <Head
        title="Plan your launch"
        sub="Tell us how you’ll launch this instance and we’ll run the right pre-flight checks."
      />
      <div className="sg-opts" role="radiogroup" aria-label="Launch mode">
        {LAUNCH_MODES.map((mode) => {
          const selected = value === mode.id;
          return (
            <label
              key={mode.id}
              className={`sg-opt goal launch ${selected ? "on" : ""}`}
            >
              <input
                type="radio"
                name="launch-mode"
                value={mode.id}
                checked={selected}
                onChange={() => onChange(mode.id)}
              />
              <span className="sg-launch-ic">{icon(mode.id)}</span>
              <div style={{ flex: 1 }}>
                <b>{mode.title}</b>
                <span className="d">{mode.description}</span>
              </div>
              <span className="sg-radio" />
            </label>
          );
        })}
      </div>
      {value && <div className="sg-note">{MODE_NOTE[value]}</div>}
      <Button onClick={onContinue} disabled={!value}>
        Continue
      </Button>
    </>
  );
}

LaunchModeStep.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  onContinue: PropTypes.func.isRequired,
};
