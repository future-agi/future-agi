import React from "react";
import PropTypes from "prop-types";
import { Button, Typography, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import PageLink from "./frame/PageLink";

const STORAGE_KEY = "agentcc_getting_started_dismissed";

const STEPS = [
  {
    label: "Gateway connected",
    key: "gatewayConnected",
    icon: "solar:shield-check-linear",
  },
  {
    label: "Add a provider",
    key: "hasProviders",
    icon: "solar:cloud-linear",
    cta: "Configure providers",
    path: "/dashboard/gateway/providers",
  },
  {
    label: "Create an API key",
    key: "hasKeys",
    icon: "solar:key-linear",
    cta: "Create key",
    path: "/dashboard/gateway/keys",
  },
  {
    label: "Send your first request",
    key: "hasRequests",
    icon: "solar:send-square-linear",
    cta: "View docs",
    href: "https://docs.futureagi.com/docs/command-center",
  },
];

function isDismissed() {
  try {
    return localStorage.getItem(STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function dismiss() {
  try {
    localStorage.setItem(STORAGE_KEY, "1");
  } catch {
    // noop
  }
}

const GettingStartedCard = ({ completionState, onDismiss }) => {
  const [dismissed, setDismissed] = React.useState(isDismissed);

  const allComplete = STEPS.every((s) => completionState[s.key]);

  if (dismissed || allComplete) return null;

  const completedCount = STEPS.filter((s) => completionState[s.key]).length;

  const handleDismiss = () => {
    dismiss();
    setDismissed(true);
    onDismiss?.();
  };

  return (
    <Section
      title="Get started with AI Gateway"
      sx={{ mb: 3 }}
      actions={
        <>
          <Typography sx={{ fontSize: 11, color: "text.tertiary" }}>
            {completedCount}/{STEPS.length}
          </Typography>
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={handleDismiss}
          >
            Dismiss
          </Button>
        </>
      }
    >
      <Stack spacing={1.5}>
        {STEPS.map((step) => {
          const done = completionState[step.key];
          return (
            <Stack
              key={step.key}
              direction="row"
              alignItems="center"
              spacing={1.5}
            >
              <Iconify
                icon={done ? "solar:check-circle-linear" : step.icon}
                width={14}
                sx={{
                  color: done ? "status.success.fg" : "text.secondary",
                  flexShrink: 0,
                }}
              />
              <Typography
                sx={{
                  flex: 1,
                  fontSize: 11,
                  color: done ? "text.disabled" : "text.primary",
                }}
              >
                {step.label}
              </Typography>
              {!done && step.cta && (
                <PageLink to={step.path} href={step.href} sx={{ fontSize: 11 }}>
                  {step.cta}
                </PageLink>
              )}
            </Stack>
          );
        })}
      </Stack>
    </Section>
  );
};

GettingStartedCard.propTypes = {
  completionState: PropTypes.shape({
    gatewayConnected: PropTypes.bool,
    hasProviders: PropTypes.bool,
    hasKeys: PropTypes.bool,
    hasRequests: PropTypes.bool,
  }).isRequired,
  onDismiss: PropTypes.func,
};

export default GettingStartedCard;
