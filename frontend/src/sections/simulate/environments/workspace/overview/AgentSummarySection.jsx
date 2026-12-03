import PropTypes from "prop-types";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useState } from "react";
import {
  Box,
  Button,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { AGENT_SUMMARY_COPY } from "./overview.constants";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { useAgentDetail } from "src/api/agents/agentDetail";

// The agent definition's provider, named the way the Agents pages name it;
// harness connector names cover the rest.
const providerLabel = (provider) =>
  VOICE_CHAT_PROVIDERS.find((p) => p.value === provider)?.label ||
  CONNECTOR_LABEL[provider] ||
  provider;

// An agent with no tracing project gets a nudge to link one.
function TracingNudge({ agentId }) {
  const { data } = useAgentDetail(agentId);
  if (!data || data.observeProject) return null;
  return (
    <Typography sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}>
      {AGENT_SUMMARY_COPY.tracingNudge}
    </Typography>
  );
}
TracingNudge.propTypes = { agentId: PropTypes.string.isRequired };

// With `onManageVersions`, a "Manage versions" action opens the agent versions.
export default function AgentSummarySection({ subject, onManageVersions }) {
  const title = subject
    ? AGENT_SUMMARY_COPY.agentTitle(subject.name, subject.active_version)
    : AGENT_SUMMARY_COPY.noAgentTitle;
  const body = subject ? null : AGENT_SUMMARY_COPY.portableBody;
  // Where the agent runs and how many versions it has, from the agent
  // definition the environment tests.
  const facts = subject
    ? [
        subject.provider && providerLabel(subject.provider),
        subject.versions_count != null &&
          AGENT_SUMMARY_COPY.versions(subject.versions_count),
      ]
        .filter(Boolean)
        .join(" · ")
    : "";
  const agentId = subject?.id;

  return (
    <Box
      sx={{
        my: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 2, py: 1.25 }}
      >
        {line.logo ? (
          <PlatformLogo id={line.logo} name={line.label} />
        ) : (
          <Iconify
            icon={line.icon}
            width={16}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        )}
        <OverflowTooltip
          title={`${subject ? `${AGENT_SUMMARY_COPY.tests} ` : ""}${line.title}${
            line.facts ? ` · ${line.facts}` : ""
          }`}
        >
          <Typography noWrap sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
            {subject && (
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {`${AGENT_SUMMARY_COPY.tests} `}
              </Box>
            )}
            <Box component="span" sx={{ fontWeight: 600 }}>
              {line.title}
            </Box>
            {line.facts && (
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {` · ${line.facts}`}
              </Box>
            )}
          </Stack>
          <Typography
            sx={{ typography: "s1", fontWeight: "fontWeightMedium", mt: 0.25 }}
          >
            {title}
          </Typography>
          {facts && (
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}
            >
              {facts}
            </Typography>
          )}
          {body && (
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}
            >
              {body}
            </Typography>
          )}
          {agentId && <TracingNudge agentId={agentId} />}
        </Box>
        {agentId && (
          <Button
            component={RouterLink}
            href={`${CONNECTED_AGENTS_PATH}/${agentId}`}
            size="small"
            variant="outlined"
            endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
            sx={{ color: "text.primary", flexShrink: 0 }}
          >
            {AGENT_SUMMARY_COPY.viewAgent}
          </Button>
        )}
        {onManageVersions && (
          <Button
            variant="outlined"
            size="small"
            aria-label={AGENT_SUMMARY_COPY.more}
            onClick={(event) => setMenuAnchor(event.currentTarget)}
          >
            <Iconify icon="solar:menu-dots-bold" width={20} />
          </IconButton>
        )}
      </Stack>
      <Menu
        anchorEl={menuAnchor}
        open={Boolean(menuAnchor)}
        onClose={() => setMenuAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {systemPrompt && (
          <MenuItem
            onClick={() => {
              setMenuAnchor(null);
              setPromptOpen(true);
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:document-text-linear" width={16} />
            </ListItemIcon>
            <ListItemText>{AGENT_SUMMARY_COPY.viewPrompt}</ListItemText>
          </MenuItem>
        )}
        {onManageVersions && (
          <MenuItem
            onClick={() => {
              setMenuAnchor(null);
              onManageVersions();
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:layers-minimalistic-linear" width={16} />
            </ListItemIcon>
            <ListItemText>{AGENT_SUMMARY_COPY.manage}</ListItemText>
          </MenuItem>
        )}
      </Menu>
      {systemPrompt && (
        <PromptDrawer
          open={promptOpen}
          onClose={() => setPromptOpen(false)}
          agentName={subject?.name}
          prompt={systemPrompt}
          origin={systemPromptOrigin}
        />
      )}
    </Box>
  );
}

AgentSummarySection.propTypes = {
  subject: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    provider: PropTypes.string,
    versions_count: PropTypes.number,
    active_version: PropTypes.string,
  }),
  onManageVersions: PropTypes.func,
  systemPrompt: PropTypes.string,
  systemPromptOrigin: PropTypes.object,
};
