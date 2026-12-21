import { useEffect, useRef, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  Link,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useSdkUrls } from "src/hooks/useSdkUrls";
import { paths } from "src/routes/paths";
import {
  agentDetailQueryKey,
  isTracingPrAvailable,
  useObserveSetupCode,
  useOpenTracingPr,
} from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import InstructionCodeCopy from "src/sections/project/NewProject/InstructionCodeCopy";
import InstructionTitle from "src/sections/project/NewProject/InstructionTitle";
import ObserveInstruments from "src/sections/project/NewProject/ObserveInstuments";
import useGitHubInstallWindow from "src/sections/settings/integrations/useGitHubInstallWindow";
import { StockDensity } from "src/theme/stock-density";
import {
  AUTO_TRACER_LANGUAGES,
  AutoTracerLanguage,
  autoTracerSnippets,
  codingAgentPrompt,
  defaultAutoTracerLanguage,
  simulationTracesCopy,
} from "./autoTracerCatalog";
import { LineSkeleton } from "./bits";
import { MONO } from "./format";

const CODE_LANGUAGES = [
  { label: "Python", value: "python", key: "Python" },
  { label: "TypeScript", value: "typescript", key: "TypeScript" },
] as const;

const snippetOf = (code: unknown): string =>
  typeof code === "string"
    ? code.replace(/^\n+/, "").replace(/\n+$/, "")
    : "Code not available";

const isSafeHttpsUrl = (url?: string | null): url is string => {
  if (!url) return false;
  try {
    return new URL(url).protocol === "https:";
  } catch {
    return false;
  }
};

function CopyCommandBlock({
  command,
  ariaLabel,
}: {
  command: string;
  ariaLabel: string;
}) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    },
    [],
  );

  const handleCopy = () => {
    if (!navigator.clipboard?.writeText) return;
    navigator.clipboard
      .writeText(command)
      .then(() => {
        setCopied(true);
        if (timerRef.current) clearTimeout(timerRef.current);
        timerRef.current = setTimeout(() => setCopied(false), 1600);
      })
      .catch(() => {});
  };

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1,
        px: 1.5,
        py: 1,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Box
        component="pre"
        sx={{
          m: 0,
          flex: 1,
          minWidth: 0,
          overflowX: "auto",
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          fontFamily: MONO,
          typography: "s2",
          color: "text.primary",
        }}
      >
        {command}
      </Box>
      <Button
        size="small"
        variant="text"
        color="inherit"
        aria-label={ariaLabel}
        onClick={handleCopy}
        startIcon={
          <Iconify
            icon={copied ? "solar:check-circle-linear" : "solar:copy-linear"}
            width={13}
          />
        }
        sx={{ flexShrink: 0, color: "text.secondary" }}
      >
        {copied ? "Copied" : "Copy"}
      </Button>
    </Box>
  );
}

function ManualCodeSetup() {
  const [language, setLanguage] = useState<"python" | "typescript">("python");
  const { data, isLoading, isSuccess, error } = useObserveSetupCode();
  const langMeta =
    CODE_LANGUAGES.find((l) => l.value === language) ?? CODE_LANGUAGES[0];
  const code = (section: string) =>
    snippetOf(
      (data as Record<string, Record<string, unknown>> | undefined)?.[
        section
      ]?.[langMeta.key],
    );

  if (isLoading) {
    return (
      <StockDensity>
        <Stack spacing={1.5}>
          <LineSkeleton width={180} data-testid="setup-code-skeleton" />
          <LineSkeleton width="60%" />
          <LineSkeleton width="40%" />
        </Stack>
      </StockDensity>
    );
  }

  if (!isSuccess || !data) {
    return (
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {(error as { message?: string } | null)?.message ||
          "Couldn't load the setup code"}
      </Typography>
    );
  }

  return (
    <Stack spacing={2.5}>
      <ToggleButtonGroup
        exclusive
        size="small"
        value={language}
        onChange={(_, value) => value && setLanguage(value)}
        aria-label="Manual code language"
        sx={{ alignSelf: "flex-start" }}
      >
        {CODE_LANGUAGES.map((l) => (
          <ToggleButton key={l.value} value={l.value}>
            {l.label}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      <Stack spacing={1}>
        <InstructionTitle
          title="Install dependencies"
          description="For more instructions, check out our "
          url="https://docs.futureagi.com/docs/observe"
          urltext="Docs"
        />
        <InstructionCodeCopy
          text={code("installation_guide")}
          language={language}
        />
      </Stack>
      <Stack spacing={1}>
        <InstructionTitle
          title="Load API keys"
          description="Load your Future AGI API keys."
        />
        <InstructionCodeCopy text={code("keys")} language={language} />
      </Stack>
      <Stack spacing={1}>
        <InstructionTitle
          title="Set up telemetry"
          description="Register your app with the tracing project before any other code runs."
        />
        <InstructionCodeCopy
          text={code("project_add_code")}
          language={language}
        />
      </Stack>
      <Stack spacing={1}>
        <InstructionTitle
          title="Set up instrumentation"
          description="Add tracing for the libraries your agent uses."
        />
        <ObserveInstruments
          data={(data as { instruments?: Record<string, unknown> }).instruments}
          isLoading={false}
          isSuccess
          error={null}
          languageTab={language}
          onLanguageChange={setLanguage}
        />
      </Stack>
    </Stack>
  );
}

interface DraftPrResult {
  pr_url?: string;
  pr_number?: number;
  branch?: string;
  created?: boolean;
}

interface PrErrorState {
  message: string;
  canInstall: boolean;
}

const INSTALLABLE_PR_ERROR_CODES = new Set([
  "tracing_pr_github_no_write_access",
  "tracing_pr_github_not_connected",
]);

function isInstallablePrError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const record = error as Record<string, unknown>;
  const response = record.response as Record<string, unknown> | undefined;
  const status =
    (typeof record.statusCode === "number" ? record.statusCode : null) ??
    (typeof response?.status === "number" ? response.status : null);
  const body =
    response?.data && typeof response.data === "object"
      ? (response.data as Record<string, unknown>)
      : record;
  const code = body.code ?? record.code;
  if (typeof code === "string") {
    if (INSTALLABLE_PR_ERROR_CODES.has(code)) return true;
    if (code === "viewer_read_only") return false;
  }
  return status === 403;
}

function DraftPullRequestRow({
  agentId,
  projectName,
  disabled,
  githubWriteAccess = true,
  githubAppConfigured = false,
}: {
  agentId: string;
  projectName: string;
  disabled: boolean;
  githubWriteAccess?: boolean | null;
  githubAppConfigured?: boolean;
}) {
  const queryClient = useQueryClient();
  const openPr = useOpenTracingPr(agentId);
  const [result, setResult] = useState<DraftPrResult | null>(null);
  const [prError, setPrError] = useState<PrErrorState | null>(null);
  const installWindow = useGitHubInstallWindow({
    onFinished: () => {
      setPrError(null);
      queryClient.invalidateQueries({ queryKey: agentDetailQueryKey(agentId) });
      queryClient.invalidateQueries({ queryKey: ["agents", "connected"] });
    },
  });

  useEffect(() => {
    setResult(null);
    setPrError(null);
  }, [agentId, projectName, githubWriteAccess]);

  const prUrl = result?.pr_url;
  const safePrUrl = isSafeHttpsUrl(prUrl) ? prUrl : null;
  const hasWriteAccess = githubWriteAccess !== false;
  const installBusy =
    installWindow.status === "waiting" || installWindow.status === "checking";
  const integrationsPath = githubAppConfigured
    ? `${paths.dashboard.settings.integrations}?platform=github`
    : paths.dashboard.settings.integrations;

  const handleOpen = () => {
    setPrError(null);
    openPr.mutate(undefined, {
      onSuccess: (data) => setResult((data as DraftPrResult) || null),
      onError: (err) =>
        setPrError({
          message: errorMessage(
            err,
            "Couldn't open a draft pull request right now.",
          ),
          canInstall: isInstallablePrError(err),
        }),
    });
  };

  const renderInstallCta = (
    label: string,
    { variant = "outlined" }: { variant?: "text" | "outlined" } = {},
  ) => {
    if (githubAppConfigured) {
      return (
        <Button
          size="small"
          variant={variant}
          color="inherit"
          disabled={disabled || installBusy}
          onClick={() => installWindow.open()}
          sx={{ flexShrink: 0 }}
        >
          {installBusy ? "Connecting…" : label}
        </Button>
      );
    }
    if (disabled) {
      return (
        <Button
          size="small"
          variant={variant}
          color="inherit"
          disabled
          sx={{ flexShrink: 0 }}
        >
          Open Integrations
        </Button>
      );
    }
    return (
      <Button
        size="small"
        variant={variant}
        color="inherit"
        component={RouterLink}
        to={integrationsPath}
        sx={{ flexShrink: 0 }}
      >
        Open Integrations
      </Button>
    );
  };

  return (
    <Box
      data-testid="tracing-draft-pr-row"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{ px: 1.5, py: 1.25 }}
      >
        <Iconify
          icon="solar:branching-paths-up-linear"
          width={14}
          sx={{ color: "text.primary", flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {hasWriteAccess
              ? "Open a draft pull request"
              : "GitHub App needed for a draft PR"}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {!hasWriteAccess
              ? "This repository is read-only here. Install the Future AGI GitHub App with write access, or use your coding agent or manual steps below."
              : safePrUrl
                ? `Draft PR${result?.pr_number ? ` #${result.pr_number}` : ""} is ready to review and merge for ${projectName}.`
                : `We open a draft PR that wires the traceAI auto tracer for ${projectName}. You add keys and merge it.`}
          </Typography>
        </Box>
        {!hasWriteAccess ? (
          renderInstallCta("Install GitHub App")
        ) : safePrUrl ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            component="a"
            href={safePrUrl}
            target="_blank"
            rel="noopener noreferrer"
            sx={{ flexShrink: 0 }}
          >
            View draft PR
          </Button>
        ) : (
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={disabled || openPr.isPending}
            onClick={handleOpen}
            startIcon={
              <Iconify icon="solar:branching-paths-up-linear" width={13} />
            }
            sx={{ flexShrink: 0 }}
          >
            {openPr.isPending ? "Opening…" : "Open a draft pull request"}
          </Button>
        )}
      </Stack>
      {installBusy && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 1.5, pb: 1.25 }}
        >
          <CircularProgress size={14} />
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {installWindow.status === "checking"
              ? "Checking GitHub connection…"
              : "Finish in the GitHub window. This updates automatically."}
          </Typography>
          {installWindow.status === "waiting" && (
            <Link
              component="button"
              type="button"
              underline="always"
              onClick={() => installWindow.focus()}
              sx={{ typography: "s3", fontWeight: 500 }}
            >
              Show window
            </Link>
          )}
        </Stack>
      )}
      {installWindow.status === "blocked" && (
        <Box sx={{ px: 1.5, pb: 1.25 }}>
          <Alert
            severity="warning"
            onClose={() => installWindow.dismiss()}
            action={
              !disabled ? (
                <Button
                  size="small"
                  color="inherit"
                  component={RouterLink}
                  to={integrationsPath}
                >
                  Open Integrations
                </Button>
              ) : undefined
            }
          >
            Your browser blocked the GitHub window. Allow pop-ups for this site
            or continue in Integrations.
          </Alert>
        </Box>
      )}
      {installWindow.status === "error" && installWindow.error && (
        <Box sx={{ px: 1.5, pb: 1.25 }}>
          <Alert
            severity="error"
            onClose={() => installWindow.dismiss()}
            action={
              !disabled ? (
                <Button
                  size="small"
                  color="inherit"
                  component={RouterLink}
                  to={integrationsPath}
                >
                  Open Integrations
                </Button>
              ) : undefined
            }
          >
            {installWindow.error}
          </Alert>
        </Box>
      )}
      {prError && (
        <Box sx={{ px: 1.5, pb: 1.25 }}>
          <Alert
            severity="error"
            action={
              prError.canInstall
                ? renderInstallCta("Install / update GitHub App", {
                    variant: "text",
                  })
                : undefined
            }
          >
            {prError.message}
          </Alert>
        </Box>
      )}
    </Box>
  );
}

export interface SendTracesSetupProps {
  projectName: string;
  agentId?: string;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  entry?: string | null;
  instrumentorPackages?: string[];
  githubWriteAccess?: boolean | null;
  githubAppConfigured?: boolean;
  canEdit?: boolean;
  hasLinkedProject?: boolean;
}

/**
 * Set up tracing for an agent using the real 6-language traceAI auto-tracer.
 * Manual register() / instrumentor steps fold under "Set it up in code instead".
 * Never shows a "Listen for traces" button; the project settles once real traces land.
 */
export default function SendTracesSetup({
  projectName,
  agentId,
  agentKind = null,
  source = null,
  provider = null,
  entry = "",
  instrumentorPackages = [],
  githubWriteAccess = null,
  githubAppConfigured = false,
  canEdit = true,
  hasLinkedProject = false,
}: SendTracesSetupProps) {
  const [autoLang, setAutoLang] = useState<AutoTracerLanguage>(() =>
    defaultAutoTracerLanguage(entry),
  );
  const [langTouched, setLangTouched] = useState(false);
  const [promptCopied, setPromptCopied] = useState(false);
  const [promptPreview, setPromptPreview] = useState(false);
  const [codeOpen, setCodeOpen] = useState(false);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sdkUrls = useSdkUrls();

  useEffect(() => {
    setLangTouched(false);
    setCodeOpen(false);
    setPromptPreview(false);
  }, [agentId]);

  useEffect(() => {
    if (!langTouched) {
      setAutoLang(defaultAutoTracerLanguage(entry));
    }
  }, [entry, langTouched]);

  useEffect(
    () => () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    },
    [],
  );

  const safeProject = projectName.trim() || "my-agent";
  const snippets = autoTracerSnippets({
    language: autoLang,
    project: safeProject,
    entry: entry || "",
    instrumentorPackages,
    sdkUrls,
  });
  const promptText = codingAgentPrompt({
    project: safeProject,
    snippets,
    sdkUrls,
  });
  const showDraftPr =
    Boolean(agentId) &&
    source === "github" &&
    hasLinkedProject &&
    isTracingPrAvailable();

  const handleCopyPrompt = () => {
    if (!navigator.clipboard?.writeText) return;
    navigator.clipboard
      .writeText(promptText)
      .then(() => {
        setPromptCopied(true);
        if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
        copyTimerRef.current = setTimeout(() => setPromptCopied(false), 1600);
      })
      .catch(() => {});
  };

  const simNote = simulationTracesCopy({
    agentKind,
    source,
    provider,
    projectName: safeProject,
  });

  const steps = [
    {
      index: 1,
      title: "Install",
      note: snippets.installNote,
      command: snippets.install,
      ariaLabel: "Copy install command",
    },
    {
      index: 2,
      title: "Set the keys",
      note: `Where the agent runs, as secrets or environment variables. FI_PROJECT_NAME sends traces to ${safeProject}.`,
      command: snippets.keys,
      ariaLabel: "Copy environment variables",
      showKeysLink: true,
    },
    {
      index: 3,
      title: snippets.startTitle,
      note: snippets.startNote,
      command: snippets.start,
      ariaLabel: "Copy start command",
    },
  ];

  return (
    <Stack spacing={2} data-testid="send-traces-setup">
      <Stack
        direction="row"
        spacing={0.75}
        alignItems="flex-start"
        data-testid="simulation-traces-note"
      >
        <Iconify
          icon="solar:info-circle-linear"
          width={13}
          sx={{ color: "text.secondary", flexShrink: 0, mt: 0.25 }}
        />
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {simNote}
        </Typography>
      </Stack>

      {showDraftPr && agentId && (
        <DraftPullRequestRow
          agentId={agentId}
          projectName={safeProject}
          disabled={!canEdit}
          githubWriteAccess={githubWriteAccess}
          githubAppConfigured={githubAppConfigured}
        />
      )}

      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          overflow: "hidden",
        }}
      >
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          spacing={1.25}
          sx={{ px: 1.5, py: 1.25 }}
        >
          <Iconify
            icon="solar:magic-stick-3-linear"
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {showDraftPr
                ? "Or let your coding agent add it"
                : "Let your coding agent add it"}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              One prompt for Claude Code, Cursor, or Codex — adds the auto
              tracer and updates the start command.{" "}
              <Link
                component="button"
                type="button"
                underline="always"
                onClick={() => setPromptPreview((prev) => !prev)}
                sx={{ typography: "s3", fontWeight: 500 }}
              >
                {promptPreview ? "Hide preview" : "Preview"}
              </Link>
            </Typography>
          </Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={handleCopyPrompt}
            startIcon={
              <Iconify
                icon={
                  promptCopied
                    ? "solar:check-circle-linear"
                    : "solar:copy-linear"
                }
                width={13}
              />
            }
            sx={{ flexShrink: 0 }}
          >
            {promptCopied ? "Copied" : "Copy prompt for your coding agent"}
          </Button>
        </Stack>
        <Collapse in={promptPreview} unmountOnExit>
          <Box
            component="pre"
            data-testid="coding-agent-prompt-preview"
            sx={{
              m: 0,
              px: 1.5,
              py: 1.25,
              maxHeight: 220,
              overflow: "auto",
              whiteSpace: "pre-wrap",
              fontFamily: MONO,
              typography: "s2",
              color: "text.secondary",
              bgcolor: "background.neutral",
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            {promptText}
          </Box>
        </Collapse>
      </Box>

      <Stack spacing={1.5}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={1}
        >
          <Box>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              Or turn it on yourself
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              One command, no tracing code: install the auto tracer, set the
              keys, and start the agent through it.
            </Typography>
          </Box>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={autoLang}
            onChange={(_, value) => {
              if (value) {
                setLangTouched(true);
                setAutoLang(value);
              }
            }}
            aria-label="Auto tracer language"
          >
            {AUTO_TRACER_LANGUAGES.map((item) => (
              <ToggleButton key={item.value} value={item.value}>
                {item.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        </Stack>

        <Stack spacing={1.5}>
          {steps.map((step) => (
            <Stack key={step.index} spacing={0.75}>
              <Stack direction="row" spacing={1} alignItems="baseline">
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: 600,
                    color: "text.primary",
                  }}
                >
                  {`${step.index}. ${step.title}`}
                </Typography>
              </Stack>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {step.note}
                {step.showKeysLink && (
                  <>
                    {" "}
                    <Link
                      component={RouterLink}
                      to={paths.dashboard.keys}
                      underline="always"
                      sx={{ typography: "s3", fontWeight: 500 }}
                    >
                      Copy them from Keys
                    </Link>
                  </>
                )}
              </Typography>
              <CopyCommandBlock
                command={step.command}
                ariaLabel={step.ariaLabel}
              />
            </Stack>
          ))}
        </Stack>
      </Stack>

      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          overflow: "hidden",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          role="button"
          tabIndex={0}
          aria-expanded={codeOpen}
          onClick={() => setCodeOpen((prev) => !prev)}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              setCodeOpen((prev) => !prev);
            }
          }}
          sx={{ px: 1.5, py: 1, cursor: "pointer" }}
        >
          <Iconify
            icon={
              codeOpen
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={13}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              Set it up in code instead
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              For custom spans with register() and instrumentors. Use one way,
              not both.
            </Typography>
          </Box>
        </Stack>
        <Collapse in={codeOpen} unmountOnExit>
          <Box
            data-testid="setup-in-code-instead"
            sx={{
              px: 1.5,
              py: 1.5,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <ManualCodeSetup />
          </Box>
        </Collapse>
      </Box>
    </Stack>
  );
}
