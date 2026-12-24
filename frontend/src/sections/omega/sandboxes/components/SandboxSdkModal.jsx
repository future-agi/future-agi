import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import { copyText } from "src/sections/omega/code/clipboard";
import { KEY_ENV, KEY_MODE, toCurl } from "src/sections/omega/code/curl";
import {
  sandboxListRequests,
  sandboxRequest,
} from "src/sections/omega/code/sandboxRequests";
import { currentScope, gatewayBaseUrl } from "src/sections/omega/code/target";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

const PLACEHOLDER_ID = "SANDBOX_ID";

const newIdempotencyKey = () =>
  globalThis.crypto?.randomUUID?.() ?? `quickstart-${Date.now().toString(36)}`;

/**
 * The HTTP tab: curl against this stack's gateway (absolute URL, personal API
 * key headers, the page's workspace), built from the same request descriptors
 * as the code panels, so the create body is the one the New sandbox drawer
 * sends for this deployment's caps rather than a fixed image or template.
 */
// eslint-disable-next-line react-refresh/only-export-components -- shared snippet builder for this modal's tests.
export function buildRestSnippet(
  sandboxId,
  caps,
  { baseUrl, scope, canCreate = false } = {},
) {
  const options = {
    baseUrl: baseUrl ?? gatewayBaseUrl(),
    mode: KEY_MODE.ENV,
    scope: scope ?? currentScope(),
  };
  const tab = {
    label: "HTTP (curl)",
    install: `# Export your API key pair first: ${KEY_ENV.API} and ${KEY_ENV.SECRET}`,
  };
  if (sandboxId) {
    return { ...tab, code: toCurl(sandboxRequest.exec(sandboxId), options) };
  }
  // Only while the page's own New button would create (cap, off state,
  // recovery and the form all allow it), so the snippet never offers a create
  // the stack would refuse.
  const create = canCreate
    ? sandboxListRequests(caps).find(
        (request) => request.id === "sandboxes.create",
      )
    : null;
  const exec = toCurl(sandboxRequest.exec(PLACEHOLDER_ID), options);
  if (!create) {
    return {
      ...tab,
      code: `# Run a command in a sandbox you can open (replace ${PLACEHOLDER_ID})\n${exec}`,
    };
  }
  return {
    ...tab,
    code: [
      "# Create a sandbox with this deployment's defaults",
      toCurl(create, { ...options, idempotencyKey: newIdempotencyKey() }),
      "",
      `# Run a command in it (replace ${PLACEHOLDER_ID} with sandbox.id from the reply)`,
      exec,
    ].join("\n"),
  };
}

const shellSingleQuote = (value) => `'${String(value).replace(/'/g, "'\\''")}'`;

// eslint-disable-next-line react-refresh/only-export-components -- shared snippet builder for this modal's tests.
export function buildSnippets(
  sandboxId,
  caps,
  canCreate,
  { baseUrl, scope } = {},
) {
  const resolvedBaseUrl = baseUrl ?? gatewayBaseUrl();
  const rest = buildRestSnippet(sandboxId, caps, {
    baseUrl: resolvedBaseUrl,
    scope,
    canCreate,
  });
  const pythonBaseUrl = JSON.stringify(resolvedBaseUrl);
  const pythonEnvSetup = [
    `os.environ["FI_BASE_URL"] = ${pythonBaseUrl}`,
    'os.environ.setdefault("FI_API_KEY", "<your-api-key>")',
    'os.environ.setdefault("FI_SECRET_KEY", "<your-secret-key>")',
  ].join("\n");
  const cliEnvSetup = [
    `export FI_BASE_URL=${shellSingleQuote(resolvedBaseUrl)}`,
    'export FI_API_KEY="${FI_API_KEY:-<your-api-key>}"',
    'export FI_SECRET_KEY="${FI_SECRET_KEY:-<your-secret-key>}"',
  ].join("\n");
  if (sandboxId) {
    return {
      python: {
        label: "Python",
        install: "pip install futureagi",
        code: `import os

${pythonEnvSetup}

from fi.sandbox import Sandbox

sb = Sandbox.connect(${JSON.stringify(sandboxId)})
res = sb.exec("python3 -c 'print(6 * 7)'")
print(res.stdout)  # 42`,
      },
      rest,
      cli: {
        label: "CLI",
        install: "pip install futureagi",
        code: `${cliEnvSetup}
# Run a command inside this sandbox (requires sandbox ID)
futureagi sandbox exec ${shellSingleQuote(sandboxId)} -- "python3 main.py"`,
      },
    };
  }
  return {
    python: {
      label: "Python",
      install: "pip install futureagi",
      code: `import os

${pythonEnvSetup}

from fi.sandbox import Sandbox

with Sandbox.create(
    template="base", cpu=2, memory_mb=4096
) as sb:
    res = sb.exec("python3 -c 'import sys; print(sys.version)'")
    print(res.stdout)`,
    },
    rest,
    cli: {
      label: "CLI",
      install: "pip install futureagi",
      code: `${cliEnvSetup}
# Create an isolated sandbox and capture its sandbox ID
SBX_ID=$(futureagi sandbox create --template base --format id)
futureagi sandbox exec "$SBX_ID" -- "python3 -c 'print(42)'"`,
    },
  };
}

export function SandboxSdkSnippets({
  sandboxId = null,
  caps = null,
  canCreate = false,
  pythonSdkReleased = false,
  cliReleased = false,
}) {
  const allSnippets = useMemo(
    () => buildSnippets(sandboxId, caps, canCreate),
    [sandboxId, caps, canCreate],
  );
  const snippets = {
    ...(pythonSdkReleased ? { python: allSnippets.python } : {}),
    rest: allSnippets.rest,
    ...(cliReleased ? { cli: allSnippets.cli } : {}),
  };
  const [chosenLang, setLang] = useState(pythonSdkReleased ? "python" : "rest");
  const lang = snippets[chosenLang] ? chosenLang : "rest";
  const [copied, setCopied] = useState("");
  const { enqueueSnackbar } = useSnackbar();
  const current = snippets[lang];

  const copy = async (key, text, button) => {
    // Without the browser's clipboard (plain http) the copy needs a place
    // inside this dialog, so it gets the button's own row.
    if (!(await copyText(text, button.parentElement))) {
      enqueueSnackbar("Couldn't copy. Select the text and copy it yourself.", {
        variant: "error",
      });
      return;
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
            {lang === "rest" ? "1. API key" : "1. Install SDK"}
          </Typography>
          <Button
            size="small"
            variant="text"
            onClick={(event) =>
              copy("install", current.install, event.currentTarget)
            }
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
            fontSize: 11,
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
            {sandboxId
              ? "2. Connect & run commands"
              : "2. Spin up & run code in 4 lines"}
          </Typography>
          <Button
            size="small"
            variant="text"
            onClick={(event) => copy("code", current.code, event.currentTarget)}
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
            fontSize: 11,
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
  caps: PropTypes.object,
  canCreate: PropTypes.bool,
  pythonSdkReleased: PropTypes.bool,
  cliReleased: PropTypes.bool,
};

export default function SandboxSdkModal({
  open,
  onClose,
  sandboxId = null,
  caps = null,
  canCreate = false,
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
          caps={caps}
          canCreate={canCreate}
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
  caps: PropTypes.object,
  canCreate: PropTypes.bool,
  pythonSdkReleased: PropTypes.bool,
  cliReleased: PropTypes.bool,
};
