import { useState, type ReactNode } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Link,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";

import CodeBlock from "src/components/code-block";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";

import SideDrawer from "../../components/SideDrawer";
import {
  RUN_FROM_CODE_COPY as COPY,
  agentPrompt,
  improveSteps,
  nodeBlocks,
  pythonBlocks,
  visibleTabs,
  type RunFromCodeBlock,
  type RunFromCodeInput,
  type RunFromCodeStep,
  type RunFromCodeTabId,
} from "./runFromCode";

interface RunFromCodeDrawerProps {
  open: boolean;
  onClose: () => void;
  env: { id: string; name?: string };
  // The header's Repeats pill, so the code runs the same number of repeats.
  trials: number;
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
          <CodeBlock code={block.code} ariaLabel={`Copy: ${block.title}`} />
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
            <CodeBlock code={step.cmd} ariaLabel={`Copy: ${step.title}`} />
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

// Run from code (opened from Run simulation ▾): the same run as Run here, from
// the SDKs, the CLI's Epoch commands or a coding agent over MCP. Tabs whose
// client is not there yet (CLI runs, CI, Environment release) are left out.
export default function RunFromCodeDrawer({
  open,
  onClose,
  env,
  trials,
}: RunFromCodeDrawerProps) {
  const { allowed: epochs } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const tabs = visibleTabs(epochs);
  const [tab, setTab] = useState<RunFromCodeTabId>("python");
  // Reset on close, so it reopens on the first tab without showing the last
  // one first; a tab that went away falls back to the first.
  const close = () => {
    setTab("python");
    onClose();
  };
  const current = tabs.find((t) => t.id === tab) ?? tabs[0];
  const input: RunFromCodeInput = {
    envId: env.id,
    envName: env.name,
    trials,
    epochs,
  };

  let body: ReactNode = null;
  if (current.id === "python") body = <Blocks blocks={pythonBlocks(input)} />;
  else if (current.id === "node") body = <Blocks blocks={nodeBlocks(input)} />;
  else if (current.id === "improve")
    body = (
      <Stack spacing={1.5}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {COPY.improveIntro}
        </Typography>
        <Steps steps={improveSteps(input)} />
      </Stack>
    );
  else
    body = (
      <Stack spacing={1.5}>
        <Section title={COPY.askAgent}>
          <CodeBlock
            code={agentPrompt(input)}
            ariaLabel={COPY.copyPrompt}
            wrap
          />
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
        <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}>
          <Stack spacing={2.5}>
            <Box>
              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}
              >
                {COPY.envId}
              </Typography>
              <CodeBlock code={env.id} ariaLabel={COPY.copyEnvId} />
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
              {(current.id === "improve" || current.id === "mcp") && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {COPY.runId}
                </Typography>
              )}
              {body}
            </Stack>
          </Stack>
        </Box>
      </Stack>
    </SideDrawer>
  );
}
