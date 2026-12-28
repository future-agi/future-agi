import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import CopyField from "src/sections/omega/deployments/components/CopyField";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";
import {
  cliInstallCommand,
  cliInstallDocsUrl,
} from "src/sections/omega/studio/release-config";

import { KEY_ENV } from "./curl";
import { useCanManageDeployments } from "./manageRole";
import { NO_RECORDING_CLASS } from "./noRecording";
import { currentScope } from "./target";
import {
  KEY_FILE_COMMAND,
  isWhereExpected,
  takesKeys,
  terminalDeployCommand,
} from "./terminalDeploy";

const COPY_FAILED = "Couldn't copy. Select the text and copy it by hand.";

function Step({ children, value, label, testId }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
      <Typography typography="s2" color="text.secondary">
        {children}
      </Typography>
      {value && (
        <CopyField
          value={value}
          label={label}
          testId={testId}
          failureMessage={COPY_FAILED}
          wrap
        />
      )}
    </Box>
  );
}

Step.propTypes = {
  children: PropTypes.node.isRequired,
  value: PropTypes.string,
  label: PropTypes.string,
  testId: PropTypes.string,
};

/**
 * The way to deploy a project from its own folder, before the requests that a
 * program would send. Only once the command line can be installed, and only for
 * a person whom the stack lets deploy. `project` is what the form on the page
 * says of the version (terminalDeployCommand); `notKept` in it are variables of
 * the version before whose values the page does not know.
 */
export default function DeployFromTerminal({ project }) {
  const isReleased = useOmegaPart(OMEGA_PART.DEPLOY_CLI);
  const canManage = useCanManageDeployments();
  const { origin } = globalThis.location;
  if (!isReleased || !canManage || !isWhereExpected(origin)) return null;
  const install = cliInstallCommand();
  const notKept = project?.notKept ?? [];

  return (
    <Box
      className={NO_RECORDING_CLASS}
      data-testid="deploy-from-terminal"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}
    >
      <Typography typography="s1" fontWeight={500} color="text.primary">
        Deploy from your terminal
      </Typography>
      {takesKeys(origin) ? (
        <>
          <Step
            value={install ?? undefined}
            label="install command"
            testId="terminal-install"
          >
            {install ? (
              "1. Install the Omega command line, once."
            ) : (
              <>
                1.{" "}
                <Link
                  href={cliInstallDocsUrl()}
                  target="_blank"
                  rel="noopener noreferrer"
                  underline="hover"
                >
                  Install the Omega command line
                </Link>
                , once.
              </>
            )}
          </Step>
          <Step
            value={KEY_FILE_COMMAND}
            label="key file command"
            testId="terminal-key-file"
          >
            2. Save your personal API key and its secret key in a file, once.
            Put them into {KEY_ENV.API} and {KEY_ENV.SECRET} first. You find and
            make keys under{" "}
            <Link
              component={RouterLink}
              href={paths.dashboard.keys}
              underline="hover"
            >
              API keys
            </Link>
            .
          </Step>
          <Step
            value={terminalDeployCommand({
              origin,
              scope: currentScope(),
              project,
            })}
            label="deploy command"
            testId="terminal-deploy"
          >
            3. Deploy, in the folder of your project.
          </Step>
          {notKept.length > 0 && (
            <Typography
              typography="s2"
              color="text.primary"
              data-testid="terminal-not-kept"
            >
              The command does not name{" "}
              {notKept.length === 1 ? "this variable" : "these variables"} of
              the version that runs now: {notKept.join(", ")}. The new version
              may start without {notKept.length === 1 ? "it" : "them"}. Add
              --env NAME=value for each one that the project still needs.
            </Typography>
          )}
        </>
      ) : (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="terminal-needs-https"
        >
          omega deploy --platform sends your API key only to an https address,
          or to localhost on the same machine. This page is open at {origin}:
          open Future AGI at an https address to deploy from a terminal.
        </Typography>
      )}
    </Box>
  );
}

DeployFromTerminal.propTypes = {
  project: PropTypes.shape({
    name: PropTypes.string,
    env: PropTypes.object,
    secretRefs: PropTypes.arrayOf(PropTypes.string),
    studio: PropTypes.bool,
    notKept: PropTypes.arrayOf(PropTypes.string),
  }),
};
