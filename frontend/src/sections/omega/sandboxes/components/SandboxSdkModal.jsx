import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

function buildSnippets(sandboxId) {
  if (sandboxId) {
    return {
      python: {
        label: "Python",
        install: "pip install futureagi",
        code: `from omega_client import Sandbox

sb = Sandbox.connect("${sandboxId}")
res = sb.exec("python3 -c 'print(6 * 7)'")
print(res.stdout)  # 42`,
      },
      rest: {
        label: "HTTP / TypeScript",
        install: "# Call the workspace Sandboxes REST API directly (or via your API key)",
        code: `const res = await fetch("/omega/api/workspace/sandboxes/${sandboxId}/exec", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ command: "node -e 'console.log(6 * 7)'" }),
});
console.log(await res.json());`,
      },
      cli: {
        label: "CLI",
        install: "brew install future-agi/tap/omega  # or download from GitHub Releases",
        code: `# Run a command inside this sandbox (requires sandbox ID)
omega sandbox exec ${sandboxId} -- "python3 main.py"`,
      },
    };
  }
  return {
    python: {
      label: "Python",
      install: "pip install futureagi",
      code: `from omega_client import Sandbox

with Sandbox.create(
    image="omega/python-3.12:latest", cpu=2, memory_mb=4096
) as sb:
    res = sb.exec("python3 -c 'import sys; print(sys.version)'")
    print(res.stdout)`,
    },
    rest: {
      label: "HTTP / TypeScript",
      install: "# Call the workspace Sandboxes REST API directly",
      code: `const created = await fetch("/omega/api/workspace/sandboxes", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ template: "python", limits: { cpus: 2, memoryMb: 4096 } }),
}).then((r) => r.json());
console.log(created.sandbox.id);`,
    },
    cli: {
      label: "CLI",
      install: "brew install future-agi/tap/omega  # or download from GitHub Releases",
      code: `# Create an isolated sandbox and capture its sandbox ID
SBX_ID=$(omega sandbox create --image omega/python-3.12:latest --format id)
omega sandbox exec "$SBX_ID" -- "python3 -c 'print(42)'"`,
    },
  };
}

export function SandboxSdkSnippets({
  sandboxId = null,
  pythonSdkReleased = false,
  cliReleased = false,
}) {
  const allSnippets = buildSnippets(sandboxId);
  const snippets = {
    ...(pythonSdkReleased ? { python: allSnippets.python } : {}),
    rest: allSnippets.rest,
    ...(cliReleased ? { cli: allSnippets.cli } : {}),
  };
  const [chosenLang, setLang] = useState(pythonSdkReleased ? "python" : "rest");
  const lang = snippets[chosenLang] ? chosenLang : "rest";
  const [copied, setCopied] = useState("");
  const current = snippets[lang];

  const copy = (key, text) => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(text).catch(() => {});
    }
    setCopied(key);
    setTimeout(() => setCopied(""), 1600);
  };

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <Tabs
        value={lang}
        onChange={(_, v) => setLang(v)}
        sx={{ borderBottom: "1px solid", borderColor: "divider" }}
      >
        {Object.entries(snippets).map(([key, item]) => (
          <Tab
            key={key}
            value={key}
            label={item.label}
            data-testid={`sdk-tab-${key}`}
          />
        ))}
      </Tabs>

      <Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            mb: 0.5,
          }}
        >
          <Typography typography="s3" color="text.secondary" fontWeight={500}>
            {lang === "rest" ? "1. REST API" : "1. Install SDK"}
          </Typography>
          <Button
            size="small"
            variant="text"
            onClick={() => copy("install", current.install)}
          >
            {copied === "install" ? "Copied" : "Copy"}
          </Button>
        </Box>
        <Box
          component="pre"
          sx={{
            m: 0,
            px: 1.5,
            py: 1,
            borderRadius: 1,
            bgcolor: "background.neutral",
            color: "text.primary",
            fontFamily: MONO,
            fontSize: 12.5,
            overflowX: "auto",
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          {current.install}
        </Box>
      </Box>

      <Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            mb: 0.5,
          }}
        >
          <Typography typography="s3" color="text.secondary" fontWeight={500}>
            {sandboxId ? "2. Connect & run commands" : "2. Spin up & run code in 4 lines"}
          </Typography>
          <Button
            size="small"
            variant="text"
            onClick={() => copy("code", current.code)}
            data-testid="sdk-copy-code"
          >
            {copied === "code" ? "Copied!" : "Copy snippet"}
          </Button>
        </Box>
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 1.75,
            borderRadius: 1,
            bgcolor: "background.neutral",
            color: "text.primary",
            fontFamily: MONO,
            fontSize: 12.5,
            lineHeight: 1.6,
            overflowX: "auto",
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          {current.code}
        </Box>
      </Box>
    </Box>
  );
}

SandboxSdkSnippets.propTypes = {
  sandboxId: PropTypes.string,
  pythonSdkReleased: PropTypes.bool,
  cliReleased: PropTypes.bool,
};

export default function SandboxSdkModal({
  open,
  onClose,
  sandboxId = null,
  pythonSdkReleased = false,
  cliReleased = false,
}) {
  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
      PaperProps={{
        sx: { borderRadius: 2, bgcolor: "background.paper" },
        "data-testid": "sandbox-sdk-modal",
      }}
    >
      <DialogTitle sx={{ pb: 1 }}>
        <Typography typography="m1" fontWeight={600}>
          {pythonSdkReleased ? "SDK Quickstart" : "API Quickstart"}
        </Typography>
        <Typography typography="s2" color="text.secondary">
          Spin up isolated cloud compute and execute code in seconds.
        </Typography>
      </DialogTitle>
      <DialogContent sx={{ pt: 1 }}>
        <SandboxSdkSnippets
          sandboxId={sandboxId}
          pythonSdkReleased={pythonSdkReleased}
          cliReleased={cliReleased}
        />
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="contained" size="small" onClick={onClose}>
          Done
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

SandboxSdkModal.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  sandboxId: PropTypes.string,
  pythonSdkReleased: PropTypes.bool,
  cliReleased: PropTypes.bool,
};
