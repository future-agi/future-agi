import { useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Tab, Typography, Switch } from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import Field from "../components/Field";
import CountryCodeSelect from "../components/CountryCodeSelect";
import { COUNTRY_BY_ISO } from "../components/countryCodes";
import { phoneNumberError } from "../components/phoneNumber";
import { PREFLIGHT_FIELD } from "src/sections/common/agents/preflightChecks";

// E.164 caps a full number at 15 digits; the country code has its own select,
// so the number field only ever holds digits.
const MAX_CONTACT_DIGITS = 15;
const toContactDigits = (value) =>
  value.replace(/\D/g, "").slice(0, MAX_CONTACT_DIGITS);

/*
  Voice contact details — how the test call reaches the agent. `mode` is web
  (WebRTC, no telephony provider) or phone (PSTN, needs a country code + number).
  `phoneOnly` (Others) has no in-browser WebRTC target, so it collapses to phone
  and hides the mode header. `inboundCalls` mirrors the old call-direction binary
  (on = agent takes inbound); `agentSpeaksFirst` tells the simulator to wait for
  the agent's greeting before replying.

  NOTE: most of this is UI-only today — the backend has no WebRTC/PSTN field,
  telephony dialing is runtime-not-ready, and call_direction / agent-speaks-first
  are inert/absent server-side. See the Hosted-platform plan's backend gaps.
*/
export default function ContactInformation({
  mode,
  onMode,
  countryIso,
  onCountryIso,
  contactNumber,
  onContactNumber,
  inboundCalls,
  onInboundCalls,
  agentSpeaksFirst,
  onAgentSpeaksFirst,
  phoneOnly = false,
  webOnly = false,
  inboundOnly = false,
}) {
  const effectiveMode = phoneOnly ? "phone" : webOnly ? "web" : mode;
  const inboundLocked = phoneOnly || inboundOnly;
  const [contactTouched, setContactTouched] = useState(false);
  const contactError = contactTouched
    ? phoneNumberError(COUNTRY_BY_ISO[countryIso]?.dial, contactNumber)
    : null;
  const header =
    effectiveMode === "phone"
      ? {
          title: "Telephony simulation (PSTN)",
          body: "A real phone call is placed over PSTN (requires a configured telephony provider).",
        }
      : {
          title: "Web simulation (WebRTC)",
          body: webOnly
            ? "Runs over WebRTC against the sandboxed clone. Phone simulation is available in Connect only mode."
            : "No phone call is placed and no telephony provider is needed.",
        };

  return (
    <Stack spacing={1}>
      {!phoneOnly && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            px: 1.5,
            py: 1.25,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography sx={{ typography: "s1", fontWeight: 500 }}>
              {header.title}
            </Typography>
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}
            >
              {header.body}
            </Typography>
          </Box>
          {!webOnly && (
            <SegmentedToggle
              value={mode}
              onChange={onMode}
              options={[
                { value: "web", label: "Web" },
                { value: "phone", label: "Phone" },
              ]}
            />
          )}
        </Stack>
      )}

      {effectiveMode === "phone" && (
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
          <Box sx={{ width: { xs: "100%", sm: 180 } }}>
            <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.5 }}>
              Country Code
            </Typography>
            <CountryCodeSelect value={countryIso} onChange={onCountryIso} />
          </Box>
          <Box sx={{ flex: 1 }}>
            <Field
              id={PREFLIGHT_FIELD.phone}
              label="Contact Number"
              required
              placeholder="Number to call for the simulation"
              value={contactNumber}
              onChange={(value) => onContactNumber(toContactDigits(value))}
              inputProps={{
                inputMode: "numeric",
                onBlur: () => setContactTouched(true),
              }}
              error={contactError}
              mono
            />
          </Box>
        </Stack>
      )}

      {effectiveMode === "phone" && (
        <ToggleRow
          checked={inboundLocked || inboundCalls}
          disabled={inboundLocked}
          onChange={onInboundCalls}
          title="Inbound Calls"
          body={
            inboundLocked
              ? "The platform calls your agent's number, so these calls are always inbound."
              : "Allows the agent to take inbound calls."
          }
        />
      )}

      <ToggleRow
        checked={agentSpeaksFirst}
        onChange={onAgentSpeaksFirst}
        title="Agent speaks first"
        body="Turn on if your agent greets first. The simulator waits for it before replying."
      />
    </Stack>
  );
}
ContactInformation.propTypes = {
  mode: PropTypes.oneOf(["web", "phone"]),
  onMode: PropTypes.func,
  countryIso: PropTypes.string,
  onCountryIso: PropTypes.func,
  contactNumber: PropTypes.string,
  onContactNumber: PropTypes.func,
  inboundCalls: PropTypes.bool,
  onInboundCalls: PropTypes.func,
  agentSpeaksFirst: PropTypes.bool,
  onAgentSpeaksFirst: PropTypes.func,
  phoneOnly: PropTypes.bool,
  webOnly: PropTypes.bool,
  inboundOnly: PropTypes.bool,
};

// Two-value segmented control: the shared SegmentedTabs, unstyled.
function SegmentedToggle({ value, onChange, options }) {
  return (
    <SegmentedTabs
      value={value}
      onChange={(_e, next) => onChange(next)}
      sx={{ alignSelf: "flex-start" }}
    >
      {options.map((o) => (
        <Tab key={o.value} value={o.value} disableRipple label={o.label} />
      ))}
    </SegmentedTabs>
  );
}
SegmentedToggle.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func,
  options: PropTypes.arrayOf(
    PropTypes.shape({ value: PropTypes.string, label: PropTypes.node }),
  ),
};

function ToggleRow({ checked, disabled = false, onChange, title, body }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s1", fontWeight: 500 }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}>
          {body}
        </Typography>
      </Box>
      <Switch
        size="small"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
        inputProps={{
          "aria-label": typeof title === "string" ? title : undefined,
        }}
      />
    </Stack>
  );
}
ToggleRow.propTypes = {
  checked: PropTypes.bool,
  disabled: PropTypes.bool,
  onChange: PropTypes.func,
  title: PropTypes.node,
  body: PropTypes.node,
};
