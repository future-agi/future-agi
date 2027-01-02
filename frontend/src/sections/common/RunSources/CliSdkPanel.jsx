// How to run your own code on a dataset, the short way: `CLI | SDK`. The CLI
// side is one-line `fagi` commands; the SDK side one snippet of about 30 lines
// (Python or TypeScript). Both are filled with the page's own ids. A file is
// only ever offered (`Prefer a file?`: the same short script, or a Jupyter
// notebook), and the full runner that needs no SDK stays closed under
// StandaloneDisclosure. Every screen that starts your code draws these parts.
import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Collapse,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CopyButton from "src/sections/common/ux/CopyButton";
import ScriptBlock, { downloadNotebook, downloadText } from "./ScriptBlock";
import {
  CLI_INSTALL,
  CLI_NEEDS,
  CLI_RESULTS_LINE,
  CLI_SIGN_IN_LINE,
  CLI_TARGET_LINE,
  PY_SDK_INSTALL,
  cliCommands,
  cliSignIn,
  shortScript,
  shortWayFor,
} from "./snippets/sdkShort";
import { buildExperimentNotebook, notebookFileName } from "./snippets/notebook";

/** One copyable command. */
export function CodeLine({ text, testId, copy, onCopied }) {
  return (
    <Stack direction="row" alignItems="center" gap={0.75} sx={{ minWidth: 0 }}>
      <Box
        component="code"
        data-testid={testId}
        sx={{
          minWidth: 0,
          flex: 1,
          px: 1,
          py: 0.5,
          borderRadius: 0.5,
          bgcolor: "background.neutral",
          typography: "s2",
          fontFamily: "monospace",
          overflowWrap: "anywhere",
          whiteSpace: "pre-wrap",
        }}
      >
        {text}
      </Box>
      <CopyButton value={text} tooltip={copy} onCopied={onCopied} />
    </Stack>
  );
}
CodeLine.propTypes = {
  text: PropTypes.string.isRequired,
  testId: PropTypes.string,
  copy: PropTypes.string.isRequired,
  onCopied: PropTypes.func,
};

export const Hint = ({ children, testId }) => (
  <Typography typography="s2" color="text.secondary" data-testid={testId}>
    {children}
  </Typography>
);
Hint.propTypes = { children: PropTypes.node, testId: PropTypes.string };

function Part({ title, children }) {
  return (
    <Stack spacing={0.5}>
      <Typography typography="s2" fontWeight="fontWeightMedium">
        {title}
      </Typography>
      {children}
    </Stack>
  );
}
Part.propTypes = { title: PropTypes.string, children: PropTypes.node };

/** `CLI | SDK`: both one click away. */
export function WayToggle({ way, onWay, testId }) {
  return (
    <ToggleButtonGroup
      size="small"
      exclusive
      value={way}
      onChange={(_, v) => v && onWay(v)}
      aria-label="How to run your code"
      data-testid={`${testId}-way`}
    >
      <ToggleButton value="cli" data-testid={`${testId}-way-cli`}>
        CLI
      </ToggleButton>
      <ToggleButton value="sdk" data-testid={`${testId}-way-sdk`}>
        SDK
      </ToggleButton>
    </ToggleButtonGroup>
  );
}
WayToggle.propTypes = {
  way: PropTypes.oneOf(["cli", "sdk"]).isRequired,
  onWay: PropTypes.func.isRequired,
  testId: PropTypes.string.isRequired,
};

const OLDER_RELEASE_FALLBACK =
  " On an older release, use the standalone script below.";

/** Install, sign in, then one command per thing you can run. */
export function CliSteps({
  ids,
  testId,
  uploadFirst = false,
  hasStandalone = false,
  harness = null,
  harnessAgent = "",
  onCopied,
  onSaved,
}) {
  const commands = cliCommands(ids);
  const harnessLabel = harness
    ? harness.custom
      ? "your command"
      : harness.name
    : null;
  const agentLines = harnessAgent
    ? harnessAgent.trimEnd().split("\n").length
    : 0;
  const upload = (
    <Part title="Upload results you already have">
      <CodeLine
        text={commands.upload}
        testId={`${testId}-cli-upload`}
        copy="Copy upload command"
        onCopied={onCopied}
      />
      <Hint testId={`${testId}-cli-results-format`}>{CLI_RESULTS_LINE}</Hint>
    </Part>
  );
  return (
    <Stack spacing={1.25} data-testid={`${testId}-cli`}>
      <Part title="Install and sign in">
        <CodeLine
          text={CLI_INSTALL}
          testId={`${testId}-install`}
          copy="Copy install command"
        />
        <CodeLine
          text={cliSignIn(ids)}
          testId={`${testId}-sign-in`}
          copy="Copy sign-in command"
        />
        {harness?.install ? (
          <CodeLine
            text={harness.install}
            testId={`${testId}-harness-install`}
            copy={`Copy the ${harness.name} install command`}
          />
        ) : null}
        <Hint testId={`${testId}-credentials`}>
          {`${CLI_SIGN_IN_LINE} ${CLI_NEEDS}${hasStandalone ? OLDER_RELEASE_FALLBACK : ""}`}
        </Hint>
      </Part>
      {uploadFirst ? upload : null}
      <Part
        title={
          harnessLabel
            ? `Run ${harnessLabel} on every row`
            : "Run your Python agent on every row"
        }
      >
        <CodeLine
          text={commands.local}
          testId={`${testId}-command`}
          copy="Copy command"
          onCopied={onCopied}
        />
        {harnessAgent ? (
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            flexWrap="wrap"
            data-testid={`${testId}-harness-agent-actions`}
          >
            <Button
              size="small"
              variant="outlined"
              disabled={Boolean(harness?.invalidCommand)}
              startIcon={
                <Iconify icon="solar:download-minimalistic-linear" width={14} />
              }
              onClick={() => {
                downloadText("agent.py", harnessAgent, "text/x-python");
                onSaved?.("agent.py");
              }}
              data-testid={`${testId}-download-agent`}
              sx={{ typography: "s2" }}
            >
              Download agent.py
            </Button>
            {harness?.invalidCommand ? null : (
              <CopyButton
                value={harnessAgent}
                tooltip="Copy short agent.py"
                onCopied={onCopied}
              />
            )}
            <Hint>
              {`Short ${agentLines}-line wrapper that runs ${harnessLabel} on each row (set AGENT_WORKDIR for a repo).`}
            </Hint>
          </Stack>
        ) : (
          <Hint>
            {`${CLI_TARGET_LINE} It makes one try per row. For a TypeScript agent or several tries, use the SDK.`}
          </Hint>
        )}
        <CodeLine
          text={PY_SDK_INSTALL}
          testId={`${testId}-cli-python-install`}
          copy="Copy Python SDK install command"
        />
        {commands.localPython ? (
          <>
            <Hint>The same run without fagi, from the futureagi package:</Hint>
            <CodeLine
              text={commands.localPython}
              testId={`${testId}-python-command`}
              copy="Copy the command without fagi"
              onCopied={onCopied}
            />
          </>
        ) : null}
      </Part>
      {/* a run that exists is filled with results, never by a new experiment */}
      {ids?.runId || harness ? null : (
        <Part title="Run a prompt saved in Future AGI">
          <CodeLine
            text={commands.platform}
            testId={`${testId}-cli-platform`}
            copy="Copy command"
          />
          <Hint>
            Future AGI runs it as a new experiment. Replace the words in
            capitals with your own.
          </Hint>
        </Part>
      )}
      {uploadFirst ? null : upload}
    </Stack>
  );
}
CliSteps.propTypes = {
  ids: PropTypes.object,
  testId: PropTypes.string.isRequired,
  uploadFirst: PropTypes.bool,
  hasStandalone: PropTypes.bool,
  harness: PropTypes.object,
  harnessAgent: PropTypes.string,
  onCopied: PropTypes.func,
  onSaved: PropTypes.func,
};

/**
 * `Prefer a file?`: the short script and the notebook. The notebook is Python
 * whatever the language above.
 */
export function ShortRunDownloads({
  ids,
  lang = "python",
  harness = null,
  testId,
  onSaved,
}) {
  const script = shortScript({ lang, ...ids, harness });
  const icon = <Iconify icon="solar:download-minimalistic-linear" width={14} />;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      flexWrap="wrap"
      data-testid={`${testId}-downloads`}
    >
      <Typography typography="s2" fontWeight="fontWeightMedium">
        Prefer a file?
      </Typography>
      <Button
        size="small"
        variant="outlined"
        disabled={Boolean(harness?.invalidCommand)}
        startIcon={icon}
        onClick={() => {
          downloadText(script.fileName, script.code);
          onSaved?.(script.fileName);
        }}
        title={`${script.fileName}: the same short SDK code`}
        data-testid={`${testId}-download-script`}
        sx={{ typography: "s2" }}
      >
        Download short script
      </Button>
      <Button
        size="small"
        variant="outlined"
        disabled={Boolean(harness?.invalidCommand)}
        startIcon={icon}
        onClick={() => {
          const name = notebookFileName(ids?.datasetName, harness);
          downloadNotebook(name, buildExperimentNotebook({ ...ids, harness }));
          onSaved?.(name);
        }}
        data-testid={`${testId}-download-notebook`}
        sx={{ typography: "s2" }}
      >
        Download Jupyter notebook (.ipynb)
      </Button>
    </Stack>
  );
}
ShortRunDownloads.propTypes = {
  ids: PropTypes.object,
  lang: PropTypes.string,
  harness: PropTypes.object,
  testId: PropTypes.string.isRequired,
  onSaved: PropTypes.func,
};

/** The full runner that uses no SDK, closed until someone asks for it. */
export function StandaloneDisclosure({
  children,
  testId,
  label = "Need a standalone script without SDK?",
  open: openProp,
  onOpen,
}) {
  const [openOwn, setOpenOwn] = useState(false);
  const open = openProp ?? openOwn;
  return (
    <Box sx={{ borderTop: "1px solid", borderColor: "divider", pt: 0.75 }}>
      <Button
        size="small"
        onClick={() => {
          setOpenOwn(!open);
          onOpen?.(!open);
        }}
        aria-expanded={open}
        startIcon={
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={14}
          />
        }
        data-testid={`${testId}-standalone-toggle`}
        sx={{ typography: "s2", color: "text.secondary", px: 0.5 }}
      >
        {label}
      </Button>
      <Collapse in={open} unmountOnExit>
        <Stack
          spacing={1}
          sx={{ pt: 0.75 }}
          data-testid={`${testId}-standalone`}
        >
          {children}
        </Stack>
      </Collapse>
    </Box>
  );
}
StandaloneDisclosure.propTypes = {
  children: PropTypes.node,
  testId: PropTypes.string.isRequired,
  label: PropTypes.string,
  open: PropTypes.bool,
  onOpen: PropTypes.func,
};

/** `Python | TypeScript` over the short snippet, which is also the file. */
export function SdkSteps({
  ids,
  lang,
  onLang,
  langs = ["python", "typescript"],
  install,
  credentials,
  testId,
  hasStandalone = false,
  harness = null,
  onCopied,
}) {
  const script = shortScript({ lang, ...ids, harness });
  // a staging build pins its own release-candidate wheel for Python
  const sdk = lang === "typescript" ? null : install;
  return (
    <Stack spacing={1} data-testid={`${testId}-sdk`}>
      {langs.length > 1 ? (
        <ToggleButtonGroup
          size="small"
          exclusive
          value={lang}
          onChange={(_, v) => v && onLang(v)}
          aria-label="Script language"
          data-testid={`${testId}-lang`}
          sx={{ alignSelf: "flex-start" }}
        >
          {langs.map((l) => (
            <ToggleButton key={l} value={l} data-testid={`${testId}-lang-${l}`}>
              {l === "typescript" ? "TypeScript" : "Python"}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      ) : null}
      {sdk?.label ? (
        <Typography
          typography="s2"
          fontWeight="fontWeightMedium"
          data-testid={`${testId}-rc-label`}
        >
          {sdk.label}
        </Typography>
      ) : null}
      <CodeLine
        text={sdk?.install ?? script.install}
        testId={`${testId}-install`}
        copy="Copy install command"
      />
      {harness?.install ? (
        <CodeLine
          text={harness.install}
          testId={`${testId}-harness-install`}
          copy={`Copy the ${harness.name} install command`}
        />
      ) : null}
      {sdk?.sha256Line ? (
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
          data-testid={`${testId}-sha256`}
        >
          {sdk.sha256Line}
        </Typography>
      ) : null}
      {sdk?.httpsLine ? (
        <Hint testId={`${testId}-https`}>{sdk.httpsLine}</Hint>
      ) : null}
      <Hint testId={`${testId}-credentials`}>
        {sdk?.label
          ? credentials
          : `${credentials} ${script.needs}${hasStandalone ? OLDER_RELEASE_FALLBACK : ""}`}
      </Hint>
      {harness?.invalidCommand ? null : (
        <>
          <ScriptBlock
            text={script.code}
            language={script.lang}
            copyTooltip="Copy the code"
            testId={`${testId}-script`}
            onCopied={onCopied}
            full
          />
          <Hint>
            {harness
              ? `Edit COMMAND to change the model, permissions or flags, and set AGENT_WORKDIR to run in a specific repository. Saved as ${script.fileName}, it runs with:`
              : `Replace the body of ${script.lang === "typescript" ? "runAgent" : "run_agent"} with a call to your agent. Saved as ${script.fileName}, it runs with:`}
          </Hint>
          <CodeLine
            text={script.runCommand}
            testId={`${testId}-command`}
            copy="Copy run command"
            onCopied={onCopied}
          />
        </>
      )}
    </Stack>
  );
}
SdkSteps.propTypes = {
  ids: PropTypes.object,
  lang: PropTypes.string,
  onLang: PropTypes.func,
  langs: PropTypes.arrayOf(PropTypes.string),
  /** `{install, label?, sha256Line?, httpsLine?}` of the Python SDK. */
  install: PropTypes.object,
  credentials: PropTypes.string,
  testId: PropTypes.string.isRequired,
  hasStandalone: PropTypes.bool,
  harness: PropTypes.object,
  onCopied: PropTypes.func,
};

/** The chosen way, the downloads, then the closed full runner (`children`). */
export default function CliSdkPanel({
  way,
  ids,
  lang,
  onLang,
  langs,
  install,
  credentials,
  testId,
  uploadFirst,
  harness = null,
  harnessAgent = "",
  standaloneLabel,
  onCopied,
  onSaved,
  standaloneOpen,
  onStandalone,
  children,
}) {
  const hasStandalone = Boolean(children);
  const effectiveLang = harness ? "python" : way === "cli" ? "python" : lang;
  const cliLacksPlan =
    way === "cli" &&
    shortWayFor({
      lang: "python",
      tries: ids?.run?.trials ?? ids?.tries,
      rowIds: ids?.rowIds?.length ? ids.rowIds : ids?.run?.rows,
    }) !== "cli";
  return (
    <Stack spacing={1.25}>
      {harness?.invalidCommand ? (
        <Typography
          typography="s2"
          color="error.main"
          data-testid={`${testId}-invalid-command`}
        >
          {`Fix the custom command (${harness.invalidReason || "invalid quoting"}) before copying or downloading.`}
        </Typography>
      ) : null}
      {cliLacksPlan ? (
        <Hint testId={`${testId}-plan-note`}>
          This run has picked rows or multiple tries — switch to SDK or the
          standalone script so every planned try is filled.
        </Hint>
      ) : null}
      {way === "cli" ? (
        <CliSteps
          ids={ids}
          testId={testId}
          uploadFirst={uploadFirst}
          hasStandalone={hasStandalone}
          harness={harness}
          harnessAgent={harnessAgent}
          onCopied={onCopied}
          onSaved={onSaved}
        />
      ) : (
        <SdkSteps
          ids={ids}
          lang={effectiveLang}
          onLang={onLang}
          langs={harness ? ["python"] : langs}
          install={install}
          credentials={credentials}
          testId={testId}
          hasStandalone={hasStandalone}
          harness={harness}
          onCopied={onCopied}
        />
      )}
      <ShortRunDownloads
        ids={ids}
        lang={effectiveLang}
        harness={harness}
        testId={testId}
        onSaved={onSaved}
      />
      {children ? (
        <StandaloneDisclosure
          testId={testId}
          label={standaloneLabel}
          open={standaloneOpen}
          onOpen={onStandalone}
        >
          {children}
        </StandaloneDisclosure>
      ) : null}
    </Stack>
  );
}
CliSdkPanel.propTypes = {
  way: PropTypes.oneOf(["cli", "sdk"]).isRequired,
  ids: PropTypes.object,
  lang: PropTypes.string,
  onLang: PropTypes.func,
  langs: PropTypes.arrayOf(PropTypes.string),
  install: PropTypes.object,
  credentials: PropTypes.string,
  testId: PropTypes.string.isRequired,
  uploadFirst: PropTypes.bool,
  harness: PropTypes.object,
  harnessAgent: PropTypes.string,
  standaloneLabel: PropTypes.string,
  onCopied: PropTypes.func,
  onSaved: PropTypes.func,
  standaloneOpen: PropTypes.bool,
  onStandalone: PropTypes.func,
  children: PropTypes.node,
};
