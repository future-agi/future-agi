import React, { useState } from "react";
import PropTypes from "prop-types";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";

import CodeBlock from "src/components/code-block";
import { SegmentedTabs } from "src/components/tabs/tabs";

import { fillGatewaySnippet } from "./personalGatewaySnippet";

// Code in a few languages, one shown at a time, in the DS code block with
// its copy control.
export default function QuickstartCode({ snippets, personalKey = "" }) {
  const [active, setActive] = useState(0);
  const template = snippets[active] || snippets[0];
  const code = fillGatewaySnippet(template.code, personalKey);
  return (
    <Stack spacing={1} sx={{ minWidth: 0 }}>
      <SegmentedTabs
        value={active}
        onChange={(_, next) => setActive(next)}
        variant="scrollable"
        scrollButtons="auto"
        aria-label="Language"
        sx={{ alignSelf: "flex-start", maxWidth: "100%" }}
      >
        {snippets.map((snippet) => (
          <Tab key={snippet.key} label={snippet.label} />
        ))}
      </SegmentedTabs>
      <CodeBlock code={code} ariaLabel={`Copy ${template.label}`} />
    </Stack>
  );
}

QuickstartCode.propTypes = {
  personalKey: PropTypes.string,
  snippets: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      code: PropTypes.string.isRequired,
    }),
  ).isRequired,
};
