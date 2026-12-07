import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import usePanelBuild from "../../hooks/usePanelBuild";
import { DEFAULT_SCENARIOS } from "../../panels/scenarioCountRules";
import { T12 } from "../drawerStyles";
import useDrawerForm from "./useDrawerForm";
import { Field, FormCard, Label, SegmentedToggle } from "./formBits";
import SecretField from "./shared/SecretField";
import {
  CUA_ENDPOINT_SECRET_REF,
  validateCuaEndpointUrl,
} from "./cuaEndpointUtils";

const SURFACE_OPTIONS = [
  { value: "browser", label: "Browser" },
  { value: "desktop", label: "Desktop" },
];

/**
 * Remote CUA endpoint (`cua_endpoint`) build form: connects an external HTTPS
 * computer-use agent speaking the `alk.cua-turn.v1` outbound turn protocol,
 * with an optional bearer token mapped to `CUA_ENDPOINT_TOKEN` and a Browser
 * or Desktop surface selector.
 */
export default function CuaEndpointForm({ onBusyChange }) {
  const build = usePanelBuild();
  const [form, set] = useDrawerForm(
    {
      name: "",
      endpoint: "",
      bearerToken: "",
      surface: "browser",
      scenarioCount: DEFAULT_SCENARIOS,
    },
    build,
  );
  const { name, endpoint, bearerToken, surface, scenarioCount } = form;
  const endpointError = validateCuaEndpointUrl(endpoint);
  const missing = !endpoint.trim()
    ? "Add an https:// endpoint URL"
    : endpointError || null;

  const buildSource = () => ({
    kind: "cua_endpoint",
    provider: "cua_endpoint",
    displayName: name.trim(),
    endpoint: endpoint.trim(),
    bearerToken: bearerToken.trim(),
    surface,
    scenarioCount: Number(scenarioCount) || undefined,
  });

  return (
    <FormCard
      intro="Connect a remote computer-use agent over HTTPS using the alk.cua-turn.v1 turn protocol. Nothing inside our sandbox is exposed inbound."
      build={build}
      scenarioCount={scenarioCount}
      onScenarioCount={set("scenarioCount")}
      canRun={!missing}
      blockedReason="Add a public https:// endpoint URL and choose Browser or Desktop, then run preflight."
      onRun={() => build.runPreflight(buildSource())}
      hint={missing}
      onBusyChange={onBusyChange}
    >
      <Field
        label="Name (optional)"
        value={name}
        onChange={set("name")}
        placeholder="Billing browser agent"
        helper="Defaults to the endpoint host name if left blank."
      />
      <Field
        label="Endpoint URL"
        required
        mono
        value={endpoint}
        onChange={set("endpoint")}
        placeholder="https://agent.example.com/turn"
        error={endpointError || null}
        helper="Every turn POSTs an observation and receives up to 10 typed surface actions."
        inputProps={{ "data-testid": "cua-endpoint-url-input" }}
      />
      <SecretField
        label="Bearer token (optional)"
        value={bearerToken}
        onChange={set("bearerToken")}
        placeholder="Paste the bearer token"
        helper={`Sent as Authorization: Bearer and stored encrypted under ${CUA_ENDPOINT_SECRET_REF}.`}
      />
      <Box>
        <Label>Surface</Label>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ mt: 0.75 }}
        >
          <SegmentedToggle
            label="Surface"
            value={surface}
            onChange={set("surface")}
            options={SURFACE_OPTIONS}
          />
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {surface === "desktop"
              ? "Full isolated desktop screen with workspace files and coordinates."
              : "Managed browser session with simulated or allowlisted websites."}
          </Typography>
        </Stack>
      </Box>
    </FormCard>
  );
}

CuaEndpointForm.propTypes = {
  onBusyChange: PropTypes.func,
};
