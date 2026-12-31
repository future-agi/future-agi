import PropTypes from "prop-types";
import { Divider, Stack, Typography } from "@mui/material";
import { cliSignIn } from "src/sections/common/RunSources/snippets/sdkShort";
import { replayBlockProps } from "src/utils/replay-block";
import { apiBaseOrigin } from "../view/apiBase";
import CopyField from "./CopyField";

const CLI_INSTALL = "npm install -g @future-agi/cli";

/** Both keys, once, and for the CLI the commands that ask for them. */
export default function KeyReveal({ keys, showCli }) {
  return (
    <Stack spacing={2}>
      <Typography variant="s1" color="text.secondary">
        Copy both keys now. You won&apos;t see them again.
      </Typography>
      <Stack spacing={1.5} {...replayBlockProps()}>
        <CopyField
          label="API key"
          value={keys.apiKey}
          masked={keys.maskedApiKey}
        />
        <CopyField
          label="Secret key"
          value={keys.secretKey}
          masked={keys.maskedSecretKey}
        />
      </Stack>
      {showCli && (
        <>
          <Divider />
          <Typography variant="s1" color="text.secondary">
            Run these in your terminal. The CLI asks for both keys.
          </Typography>
          <Stack spacing={1.5}>
            <CopyField label="Install command" value={CLI_INSTALL} />
            <CopyField
              label="Sign-in command"
              value={cliSignIn({ baseUrl: apiBaseOrigin() })}
            />
          </Stack>
        </>
      )}
    </Stack>
  );
}

KeyReveal.propTypes = {
  keys: PropTypes.shape({
    apiKey: PropTypes.string,
    secretKey: PropTypes.string,
    maskedApiKey: PropTypes.string,
    maskedSecretKey: PropTypes.string,
  }).isRequired,
  showCli: PropTypes.bool,
};
