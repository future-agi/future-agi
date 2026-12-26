import { Box, Button, Typography } from "@mui/material";
import type { ReactNode } from "react";
import SvgColor from "src/components/svg-color";
import { spin } from "../../../animations/animations";

const SPINNING = `${spin} 1s linear infinite`;

interface NoteProps {
  color: string;
  gap: number;
  icon: ReactNode;
  children: ReactNode;
}

const Note = ({ color, gap, icon, children }: NoteProps) => (
  <Box
    sx={{
      display: "flex",
      flexDirection: "row",
      alignItems: "center",
      gap,
      color,
    }}
  >
    {icon}
    <Typography typography="s3" fontWeight="fontWeightMedium">
      {children}
    </Typography>
  </Box>
);

interface ProviderSyncStatusProps {
  provider?: string;
  isSyncing: boolean;
  showsSynced: boolean;
}

export function ProviderSyncStatus({
  provider,
  isSyncing,
  showsSynced,
}: ProviderSyncStatusProps) {
  if (isSyncing) {
    return (
      <Note
        color="status.info.fg"
        gap={1}
        icon={
          <SvgColor
            src="/assets/icons/ic_refresh.svg"
            sx={{ animation: SPINNING, width: "14px", height: "14px" }}
          />
        }
      >
        {`Syncing with ${provider}...`}
      </Note>
    );
  }
  if (!showsSynced) return null;
  return (
    <Note
      color="status.success.fg"
      gap={0.5}
      icon={
        <SvgColor
          src="/assets/icons/ic_success_fill.svg"
          sx={{ width: 14, height: 14, color: "status.success.fg" }}
        />
      }
    >
      {`Synced with ${provider}`}
    </Note>
  );
}

interface ProviderSyncButtonProps {
  isSyncing: boolean;
  onClick: () => void;
}

export const ProviderSyncButton = ({
  isSyncing,
  onClick,
}: ProviderSyncButtonProps) => (
  <Button
    variant="outlined"
    color="primary"
    disabled={isSyncing}
    sx={{ flexShrink: 0 }}
    startIcon={
      <SvgColor
        src="/assets/icons/ic_refresh.svg"
        sx={{ animation: isSyncing ? SPINNING : "none" }}
      />
    }
    onClick={onClick}
  >
    Sync with provider
  </Button>
);
