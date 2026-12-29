import { useMutation } from "@tanstack/react-query";
import { Button, Typography } from "@mui/material";
import type { SxProps, Theme } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";

interface AskFailure {
  askReason?: string;
}

interface AskSelectionButtonProps {
  onAsk: () => Promise<void>;
  disabledReason?: string | null;
  sx?: SxProps<Theme>;
}

/**
 * Asks a question about the ticked calls. Asking reads the selection first; a
 * failed read, or a selection whose calls pass the ask's limit once read, is
 * said beside the button. Key it by the selection: a new one is a new
 * question, so the last one's message no longer holds.
 */
export default function AskSelectionButton({
  onAsk,
  disabledReason = null,
  sx,
}: AskSelectionButtonProps) {
  const ask = useMutation<void, AskFailure>({
    mutationFn: () => onAsk(),
    networkMode: "always",
    meta: { errorHandled: true },
  });

  return (
    <>
      <CustomTooltip
        show={!!disabledReason}
        type="black"
        size="small"
        arrow
        title={disabledReason}
      >
        <span>
          <Button
            size="small"
            variant="outlined"
            disabled={!!disabledReason || ask.isPending}
            onClick={() => ask.mutate()}
            startIcon={
              <Iconify icon="solar:question-circle-linear" width={14} />
            }
            sx={sx}
          >
            Ask a question
          </Button>
        </span>
      </CustomTooltip>
      {ask.isError && (
        <Typography
          role="alert"
          sx={{ typography: "s3", color: "error.main", whiteSpace: "nowrap" }}
        >
          {ask.error.askReason ?? "Couldn't read the selected calls"}
        </Typography>
      )}
    </>
  );
}
