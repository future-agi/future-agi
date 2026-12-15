import { useContext, useState, type ReactNode } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { Link as RouterLink } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Chip,
  Link,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";

import CodeBlock from "src/components/code-block";
import { useSimulationRunPolicy } from "src/api/simulate-environments/runPolicy";
import {
  mintRlTrainerKey,
  useRlAccess,
  type MintedRlTrainerKey,
  type RlAccessResponse,
} from "src/api/simulate-environments/rlAccess";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useSdkUrls } from "src/hooks/useSdkUrls";
import { paths } from "src/routes/paths";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

import SideDrawer from "../../components/SideDrawer";
import {
  openRewardExample,
  rlAccessLookupCommand,
  RUN_FROM_CODE_COPY as COPY,
  visibleTabs,
  type RunFromCodeBlock,
  type RunFromCodeInput,
  type RunFromCodeStep,
  type RunFromCodeTab,
  type RunFromCodeTabId,
  type SdkUrls,
} from "./runFromCode";

interface RunFromCodeDrawerProps {
  open: boolean;
  onClose: () => void;
  env: { id: string; name?: string };
  // The header's Repeats pill, so the code runs the same number of repeats.
  trials: number;
  /** Optional per-run credit limit override; otherwise reads workspace policy max. */
  maxCredits?: number | null;
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Box>
      <Typography sx={{ typography: "m3", mb: 0.75 }}>{title}</Typography>
      {children}
    </Box>
  );
}

function Blocks({ blocks }: { blocks: RunFromCodeBlock[] }) {
  return (
    <Stack spacing={2}>
      {blocks.map((block) => (
        <Section key={block.title} title={block.title}>
          <CodeBlock
            code={block.code}
            ariaLabel={`Copy: ${block.title}`}
            quietScrollbar
          />
        </Section>
      ))}
    </Stack>
  );
}

function Steps({ steps }: { steps: RunFromCodeStep[] }) {
  return (
    <Stack component="ol" spacing={2.5} sx={{ m: 0, p: 0, listStyle: "none" }}>
      {steps.map((step, index) => (
        <Stack component="li" key={step.title} direction="row" spacing={1.5}>
          <Box
            aria-hidden
            sx={{
              width: 20,
              height: 20,
              flexShrink: 0,
              borderRadius: "50%",
              border: 1,
              borderColor: "divider",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              typography: "s3",
              color: "text.secondary",
            }}
          >
            {index + 1}
          </Box>
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography sx={{ typography: "s1", fontWeight: 500 }}>
              {step.title}
            </Typography>
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mb: 0.75 }}
            >
              {step.body}
            </Typography>
            <CodeBlock
              code={step.cmd}
              ariaLabel={`Copy: ${step.title}`}
              wrap
              hangingIndent
            />
            {step.hint && (
              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
              >
                {step.hint}
              </Typography>
            )}
          </Box>
        </Stack>
      ))}
    </Stack>
  );
}

function AgentPrompt({ prompt }: { prompt: string }) {
  return (
    <Stack spacing={1.5}>
      <Section title={COPY.askAgent}>
        <CodeBlock code={prompt} ariaLabel={COPY.copyPrompt} wrap />
      </Section>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {COPY.mcpNote}{" "}
        <Link
          component={RouterLink}
          to={paths.dashboard.settings.mcpServer}
          underline="always"
          sx={{ color: "inherit" }}
        >
          {COPY.mcpLink}
        </Link>
        .
      </Typography>
    </Stack>
  );
}

// Key names are unique per organization, so each mint gets its own suffix:
// a second mint for the same environment (a lost secret, a teammate) must not
// collide with the first.
function rlTrainerKeyName(envId: string): string {
  const stamp = Date.now().toString(36);
  const random = Math.random().toString(36).slice(2, 6);
  return `rl-trainer-${envId.slice(0, 8)}-${stamp}${random}`;
}

// The API client rejects with the response's error body ({ message, result, ... }).
function mintErrorMessage(error: unknown): string {
  const body = (error ?? {}) as { message?: unknown; result?: unknown };
  const server =
    typeof body.message === "string" && body.message
      ? body.message
      : typeof body.result === "string" && body.result
        ? body.result
        : "";
  return server
    ? `Could not mint an RL trainer key: ${server}`
    : "Could not mint an RL trainer key.";
}

interface TabBodyProps {
  tab: RunFromCodeTab;
  input: RunFromCodeInput;
}


function RlTrainPanelContent({
  input,
  sdkUrls,
  rlAccess,
  loading,
}: {
  input: RunFromCodeInput;
  sdkUrls: SdkUrls | null;
  rlAccess?: RlAccessResponse;
  loading: boolean;
}) {
  const [minting, setMinting] = useState(false);
  const [mintError, setMintError] = useState<string | null>(null);
  const [mintedKey, setMintedKey] = useState<MintedRlTrainerKey | null>(null);

  const apiOrigin = sdkUrls?.apiUrl || "https://api.futureagi.com";
  const baseUrl =
    rlAccess?.lock?.base_url ||
    `${apiOrigin.replace(/\/+$/, "")}/simulate/api/rl/v1`;
  const locked = rlAccess?.locked ?? false;
  const served = Boolean(
    rlAccess?.lock?.served_to_trainers && rlAccess?.lock?.env_name,
  );
  const envName = rlAccess?.lock?.env_name ?? null;
  const exampleEnvName = envName ?? "<env-name>";
  const trainTasks = rlAccess?.lock?.train_tasks ?? 0;
  const testTasks = rlAccess?.lock?.test_tasks ?? 0;

  const handleMintKey = async () => {
    setMinting(true);
    setMintError(null);
    try {
      const key = await mintRlTrainerKey({
        keyName: rlTrainerKeyName(input.envId),
        environmentId: input.envId,
      });
      setMintedKey(key);
    } catch (error) {
      setMintError(mintErrorMessage(error));
    } finally {
      setMinting(false);
    }
  };

  const lockChipLabel = loading
    ? "Checking lock..."
    : !locked
      ? "Unlocked — lock environment to train"
      : served
        ? "Locked for training"
        : "Locked — not served to trainers yet";

  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        Connect an external RL trainer to this environment using the Open Reward
        Standard front door.
      </Typography>

      <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
        <Chip
          size="small"
          label={lockChipLabel}
          color={locked && served ? "success" : "warning"}
          variant="outlined"
        />
        {rlAccess?.lock && (
          <Chip
            size="small"
            label={`Train ${trainTasks} · Test ${testTasks}`}
            variant="outlined"
          />
        )}
      </Stack>

      {locked && !served && !loading && (
        <Alert severity="warning">
          This locked environment is not yet served to external trainers (ensure
          the locked release has at least one servable train-split task).
        </Alert>
      )}

      <Section title="Open Reward base URL">
        <CodeBlock
          code={baseUrl}
          ariaLabel="Copy: Open Reward base URL"
          quietScrollbar
        />
      </Section>

      <Section title="Environment name (X-Deployment)">
        {envName ? (
          <CodeBlock
            code={envName}
            ariaLabel="Copy: RL environment name"
            quietScrollbar
          />
        ) : (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {locked
              ? "Not served to trainers yet — no deployment name is available."
              : "Lock this environment to generate its trainer deployment name."}
          </Typography>
        )}
      </Section>

      <Section title="RL trainer API key">
        <Stack spacing={1}>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Mint an <code>rl_trainer</code> key scoped to this environment so
            your external trainer can access the train split only.
          </Typography>
          <Box>
            <Button
              size="small"
              variant="outlined"
              onClick={handleMintKey}
              disabled={minting}
            >
              {minting ? "Minting key..." : "Mint RL trainer key"}
            </Button>
          </Box>
          {mintError && <Alert severity="error">{mintError}</Alert>}
          {mintedKey && (
            <Stack spacing={1} className={REPLAY_BLOCK_CLASS} data-sentry-block>
              <Alert severity="success">
                Save these credentials now — the secret key is shown once.
              </Alert>
              <CodeBlock
                code={`export FI_RL_API_KEY="${mintedKey.api_key ?? ""}"
export FI_RL_SECRET_KEY="${mintedKey.secret_key ?? ""}"`}
                ariaLabel="Copy: RL trainer credentials"
                quietScrollbar
              />
            </Stack>
          )}
        </Stack>
      </Section>

      <Section title="Open Reward client example (Python)">
        <CodeBlock
          code={openRewardExample({ baseUrl, envName: exampleEnvName })}
          ariaLabel="Copy: Open Reward client example"
          quietScrollbar
        />
      </Section>

      <Section title="Inspect RL access via REST API">
        <CodeBlock
          code={rlAccessLookupCommand({
            apiUrl: apiOrigin,
            envId: input.envId,
          })}
          ariaLabel="Copy: RL access lookup command"
          wrap
        />
      </Section>

      <Alert severity="info">
        <strong>Checkpoints &amp; deployment ownership:</strong> Your external
        trainer owns model weights, checkpoints, and deployment. Future AGI
        hosts the locked environment, tool execution, and reward scoring.
      </Alert>
    </Stack>
  );
}

function RlTrainPanel({
  input,
  sdkUrls,
}: {
  input: RunFromCodeInput;
  sdkUrls: SdkUrls | null;
}) {
  const queryClient = useContext(QueryClientContext);
  if (!queryClient) {
    return (
      <RlTrainPanelContent
        input={input}
        sdkUrls={sdkUrls}
        rlAccess={undefined}
        loading={false}
      />
    );
  }
  return <RlTrainPanelWithQuery input={input} sdkUrls={sdkUrls} />;
}

function RlTrainPanelWithQuery({
  input,
  sdkUrls,
}: {
  input: RunFromCodeInput;
  sdkUrls: SdkUrls | null;
}) {
  const { data, isLoading } = useRlAccess(input.envId, { enabled: true });
  return (
    <RlTrainPanelContent
      input={input}
      sdkUrls={sdkUrls}
      rlAccess={data}
      loading={isLoading}
    />
  );
}

// The open tab's code, with the SDK URLs it was given.
function TabBody({
  tab,
  input,
  sdkUrls,
}: TabBodyProps & { sdkUrls: SdkUrls | null }) {
  const withUrls: RunFromCodeInput = { ...input, sdkUrls };
  switch (tab.kind) {
    case "blocks":
      return (
        <Stack spacing={1.5}>
          {tab.intro && (
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {tab.intro}
            </Typography>
          )}
          {tab.id === "ci" && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.ciSecrets}
            </Typography>
          )}
          <Blocks blocks={tab.blocks(withUrls)} />
        </Stack>
      );
    case "steps":
      return (
        <Stack spacing={1.5}>
          {tab.intro && (
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {tab.intro}
            </Typography>
          )}
          <Steps steps={tab.steps(withUrls)} />
        </Stack>
      );
    case "prompt":
      return <AgentPrompt prompt={tab.prompt(withUrls)} />;
    case "rl_access":
      return <RlTrainPanel input={input} sdkUrls={sdkUrls} />;
  }
}

// TabBody plus this install's SDK URLs. It mounts only while the drawer is
// open, so the read waits until then, and only under a query client.
function TabBodyWithSdkUrls(props: TabBodyProps) {
  const sdkUrls = useSdkUrls();
  return <TabBody {...props} sdkUrls={sdkUrls} />;
}

function PolicyBackedMaxCredits({
  open,
  children,
}: {
  open: boolean;
  children: (maxCredits: number | null) => ReactNode;
}) {
  const { data: runPolicy } = useSimulationRunPolicy({ enabled: open });
  const maxCredits = runPolicy?.billing_active
    ? runPolicy.max_run_credits
    : null;
  return <>{children(maxCredits)}</>;
}

// Run from code (opened from Run simulation ▾): the same run as Run here, from
// the CLI, SDKs, a scheduled CI job over the REST API, or a coding agent over
// MCP. Tabs whose client is not there yet (Environment release) are left out.
export default function RunFromCodeDrawer({
  open,
  onClose,
  env,
  trials,
  maxCredits,
}: RunFromCodeDrawerProps) {
  const queryClient = useContext(QueryClientContext);
  const { allowed: epochs } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const tabs = visibleTabs(epochs);
  const [tab, setTab] = useState<RunFromCodeTabId>("cli");
  // Reset on close, so it reopens on the first tab without showing the last
  // one first; a tab that went away falls back to the first.
  const close = () => {
    setTab("cli");
    onClose();
  };
  const current = tabs.find((t) => t.id === tab) ?? tabs[0];

  const renderDrawer = (effectiveMaxCredits: number | null) => {
    const input: RunFromCodeInput = {
      envId: env.id,
      envName: env.name,
      trials,
      epochs,
      maxCredits: effectiveMaxCredits,
    };

    return (
      <SideDrawer open={open} onClose={close} width={640}>
        <Stack
          role="dialog"
          aria-label={COPY.title}
          sx={{ height: "100%", minHeight: 0 }}
        >
          <Box
            sx={{
              px: 2.5,
              py: 2,
              pr: 6,
              borderBottom: 1,
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Typography component="h2" sx={{ typography: "m1" }}>
              {COPY.title}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
              {COPY.subtitle}
            </Typography>
          </Box>
          <Box
            sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}
          >
            <Stack spacing={2.5}>
              <Box>
                <Typography
                  sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}
                >
                  {COPY.envId}
                </Typography>
                <CodeBlock
                  code={env.id}
                  ariaLabel={COPY.copyEnvId}
                  wrap
                  hangingIndent
                />
              </Box>
              <ToggleButtonGroup
                exclusive
                size="small"
                value={current.id}
                onChange={(_, value: RunFromCodeTabId | null) =>
                  value && setTab(value)
                }
                aria-label={COPY.tabs}
              >
                {tabs.map((t) => (
                  <ToggleButton key={t.id} value={t.id}>
                    {t.label}
                  </ToggleButton>
                ))}
              </ToggleButtonGroup>
              <Stack spacing={1.5}>
                {current.needs && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {COPY.needs(current.needs)}
                  </Typography>
                )}
                {current.usesRunId && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {COPY.runId}
                  </Typography>
                )}
                {queryClient ? (
                  <TabBodyWithSdkUrls tab={current} input={input} />
                ) : (
                  <TabBody tab={current} input={input} sdkUrls={null} />
                )}
              </Stack>
            </Stack>
          </Box>
        </Stack>
      </SideDrawer>
    );
  };

  if (maxCredits !== undefined || !queryClient) {
    return renderDrawer(maxCredits ?? null);
  }
  return (
    <PolicyBackedMaxCredits open={open}>{renderDrawer}</PolicyBackedMaxCredits>
  );
}
