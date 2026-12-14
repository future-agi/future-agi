import { useState } from "react";
import {
  Box,
  ButtonBase,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { injectComposerScaffold } from "../../buildEnvironment/console/composerScaffoldBus";
import { focusBuilderChat } from "../../buildEnvironment/console/builderChatFocusBus";

export interface BuilderEditCommandValues {
  caller_goal?: string;
  setup?: string;
  measure?: string;
}

export interface BuilderEditCommandsProps {
  scenarioName: string;
  values?: BuilderEditCommandValues;
}

type BuilderCommandId = keyof BuilderEditCommandValues;

interface CommandItem {
  id: BuilderCommandId;
  label: string;
  fallbackValue: string;
  buildCommand: (scenarioName: string) => string;
}

const BUILDER_COMMANDS: readonly CommandItem[] = [
  {
    id: "caller_goal",
    label: "What the caller wants",
    fallbackValue: "—",
    buildCommand: (name) => `change what the caller wants in ${name} to …`,
  },
  {
    id: "setup",
    label: "Setup / world state",
    fallbackValue: "seeded from the environment",
    buildCommand: (name) => `change the setup for ${name} to …`,
  },
  {
    id: "measure",
    label: "What we measure (checks)",
    fallbackValue:
      "graded against the passes-when line + the derived sub-goals",
    buildCommand: (name) => `change the checks on ${name} to …`,
  },
];

export default function BuilderEditCommands({
  scenarioName,
  values,
}: BuilderEditCommandsProps) {
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const resolvedName = scenarioName || "this scenario";

  const handleCopy = async (id: string, command: string) => {
    if (!navigator?.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(command);
      setCopiedId(id);
    } catch {
      setCopiedId(null);
    }
  };

  const handleOpenInBuilder = (command: string) => {
    injectComposerScaffold(command);
    focusBuilderChat();
  };

  return (
    <Stack spacing={1.5} data-testid="builder-edit-commands">
      <Box>
        <Typography
          sx={{
            typography: "s1",
            fontWeight: "fontWeightSemiBold",
            color: "text.primary",
            mb: 0.375,
          }}
        >
          Edit through the builder
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          Locked to the verification proof — ask the builder on the left to
          change them.
        </Typography>
      </Box>

      <Stack spacing={1.25}>
        {BUILDER_COMMANDS.map((item) => {
          const command = item.buildCommand(resolvedName);
          const isCopied = copiedId === item.id;
          const displayValue = values?.[item.id]?.trim() || item.fallbackValue;
          return (
            <Box
              key={item.id}
              sx={{
                p: 2,
                borderRadius: "8px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Stack direction="row" alignItems="flex-start" spacing={1.25}>
                <Iconify
                  icon="solar:lock-keyhole-minimalistic-linear"
                  width={14}
                  sx={{ color: "text.tertiary", mt: "3px", flexShrink: 0 }}
                />
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography
                    sx={{
                      typography: "s2",
                      fontWeight: "fontWeightSemiBold",
                      color: "text.secondary",
                      mb: 0.375,
                    }}
                  >
                    {item.label}
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s1",
                      color: "text.primary",
                      whiteSpace: "pre-line",
                      display: "-webkit-box",
                      WebkitLineClamp: 3,
                      WebkitBoxOrient: "vertical",
                      overflow: "hidden",
                    }}
                  >
                    {displayValue}
                  </Typography>
                  <Stack
                    direction="row"
                    alignItems="center"
                    sx={{
                      mt: 1,
                      borderRadius: "6px",
                      border: "1px solid",
                      borderColor: "divider",
                      bgcolor: "background.paper",
                      overflow: "hidden",
                      maxWidth: "100%",
                      transition: "border-color 120ms ease",
                      "&:hover": { borderColor: "text.primary" },
                    }}
                  >
                    <Tooltip
                      arrow
                      placement="top"
                      title="Send this to the builder chat"
                    >
                      <ButtonBase
                        type="button"
                        aria-label={`Open in builder for ${item.label}`}
                        onClick={() => handleOpenInBuilder(command)}
                        sx={{
                          flex: 1,
                          minWidth: 0,
                          display: "flex",
                          alignItems: "center",
                          gap: 0.75,
                          px: 1,
                          py: 0.625,
                          textAlign: "left",
                          color: "text.secondary",
                          "&:hover, &:focus-visible": {
                            color: "text.primary",
                            outline: "none",
                          },
                        }}
                      >
                        <Iconify
                          icon="solar:chat-round-line-linear"
                          width={13}
                          sx={{ color: "inherit", flexShrink: 0 }}
                        />
                        <Typography
                          component="code"
                          noWrap
                          sx={{
                            typography: "code_sm",
                            color: "inherit",
                            flex: 1,
                            minWidth: 0,
                          }}
                        >
                          {command}
                        </Typography>
                        <Iconify
                          icon="solar:arrow-right-linear"
                          width={13}
                          sx={{ color: "inherit", flexShrink: 0 }}
                        />
                      </ButtonBase>
                    </Tooltip>
                    <Tooltip
                      arrow
                      placement="top"
                      title={isCopied ? "Copied" : "Copy command"}
                    >
                      <IconButton
                        size="small"
                        aria-label={`Copy command for ${item.label}`}
                        data-copied={isCopied ? "true" : "false"}
                        onClick={() => handleCopy(item.id, command)}
                        sx={{
                          color: isCopied ? "status.success.fg" : "text.tertiary",
                          flexShrink: 0,
                          mr: 0.25,
                          "&:hover": { color: "text.primary" },
                        }}
                      >
                        <Iconify
                          icon={
                            isCopied
                              ? "solar:check-circle-linear"
                              : "solar:copy-linear"
                          }
                          width={14}
                        />
                      </IconButton>
                    </Tooltip>
                  </Stack>
                </Box>
              </Stack>
            </Box>
          );
        })}
      </Stack>

      <Stack
        direction="row"
        spacing={1.25}
        alignItems="flex-start"
        sx={{
          p: 1.75,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "status.discovery.border",
          bgcolor: "status.discovery.bg",
        }}
      >
        <Iconify
          icon="solar:shield-check-linear"
          width={16}
          sx={{ color: "primary.main", flexShrink: 0, mt: "1px" }}
        />
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          Scenarios are verified before they land, so edits go through the
          builder, which re-checks on save.
        </Typography>
      </Stack>
    </Stack>
  );
}
