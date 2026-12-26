import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import { startSteps } from "../lib/startSteps";

import CopyCommand from "./CopyCommand";

const OMEGA_SOURCE = "https://github.com/future-agi/omega";

// What the downloaded files need before they start, beside the download and
// before it: Node, the packages they import, and the lines that install and
// run them. The files name Omega's packages as a checkout of Omega does, and
// npm has them under other names, so without these lines Node only says that
// it cannot find a package.
export default function StartSteps({ name, version, start, keyless }) {
  if (!start) return null;
  const steps = startSteps(name, version, start);
  return (
    <Box
      data-testid="hub-start"
      sx={{
        flex: "1 1 100%",
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1,
        pt: 1.25,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        component="h3"
        typography="s1"
        fontWeight="fontWeightSemiBold"
        color="text.primary"
      >
        Start it on your computer
      </Typography>
      {steps ? (
        <>
          <Typography typography="s2" color="text.secondary">
            {`You need Node.js ${start.node} or newer.${start.packages?.length ? " The second line installs the packages that the files import." : ""}${keyless ? ` ${keyless}` : ""}`}
          </Typography>
          <Typography typography="s2" color="text.secondary">
            {`In the folder with the downloaded file, run these lines. On Windows use Git Bash or WSL.${start.chromium ? " On Linux Chromium can also need system libraries: npx playwright install-deps chromium." : ""}`}
          </Typography>
          <CopyCommand
            text={steps}
            label="Copy the lines that start it"
            testId="hub-start-steps"
          />
        </>
      ) : (
        <Typography typography="s2" color="text.secondary">
          The files start only inside a{" "}
          <Link href={OMEGA_SOURCE} target="_blank" rel="noopener noreferrer">
            checkout of Omega
          </Link>
          , because they use parts of it that npm does not have.
        </Typography>
      )}
    </Box>
  );
}

StartSteps.propTypes = {
  name: PropTypes.string.isRequired,
  version: PropTypes.string.isRequired,
  start: PropTypes.shape({
    node: PropTypes.string,
    checkout: PropTypes.bool,
    packages: PropTypes.arrayOf(PropTypes.string),
    chromium: PropTypes.bool,
    run: PropTypes.string,
  }),
  keyless: PropTypes.string,
};
