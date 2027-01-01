import { Stack, Typography } from "@mui/material";

import CodeBlock from "src/components/code-block";
import Section from "src/components/section";
import { useCodingAgentAttemptsEnabled } from "src/api/simulate-environments/codingAgent";

interface SetupStep {
  title: string;
  body?: string;
  code?: string;
}

const STEPS: SetupStep[] = [
  {
    title: "1. Connect the Future AGI MCP server (recommended)",
    body: "Follow Connect your IDE above (Claude Code plugin, Cursor, or Codex). Your coding agent submits each fix version directly with the submit_epoch_attempt MCP tool.",
  },
  {
    title: "2. Or install the Future AGI CLI",
    body: "Or run it without installing: put npx -p @future-agi/cli fagi in place of fagi.",
    code: "npm install -g @future-agi/cli",
  },
  {
    title: "3. Sign in (CLI only)",
    code: "fagi auth login",
  },
];

// How a person's own coding agent fixes a failed run: the MCP server and the `fagi`
// CLI, on its own login. Shown only while the deployment lets coding agents submit
// attempts.
export default function CodingAgentSetup() {
  const enabled = useCodingAgentAttemptsEnabled();
  if (!enabled) return null;
  return (
    <Section
      variant="panel"
      data-testid="coding-agent-setup"
      title="IDE & coding agents"
      description="Let Claude Code, Cursor or Codex fix a failed run. On a finished run, choose Fix with your coding agent and paste the brief into your agent."
      sx={{ p: 3, mb: 3 }}
    >
      <Stack spacing={2}>
        {STEPS.map((step) => (
          <Stack key={step.title} spacing={0.75}>
            <Typography sx={{ typography: "s1", fontWeight: 600 }}>
              {step.title}
            </Typography>
            {step.body && (
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {step.body}
              </Typography>
            )}
            {step.code && <CodeBlock code={step.code} />}
          </Stack>
        ))}
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          Each fix version your agent submits with the{" "}
          <code>submit_epoch_attempt</code> MCP tool or{" "}
          <code>fagi epoch submit</code> becomes a candidate (up to 4 per run).
          Future AGI runs it as a short Epoch, sends back a verdict, and checks
          each fix on cases your agent wasn&apos;t given, when the run holds
          some back.
        </Typography>
      </Stack>
    </Section>
  );
}
