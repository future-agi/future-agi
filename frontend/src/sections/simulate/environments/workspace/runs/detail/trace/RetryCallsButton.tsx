import { useState } from "react";
import { Button } from "@mui/material";

interface RetryCallsButtonProps {
  onRetry?: () => unknown;
}

export default function RetryCallsButton({ onRetry }: RetryCallsButtonProps) {
  const [retrying, setRetrying] = useState(false);

  const retry = async () => {
    setRetrying(true);
    try {
      await onRetry?.();
    } finally {
      setRetrying(false);
    }
  };

  return (
    <Button size="small" variant="outlined" disabled={retrying} onClick={retry}>
      {retrying ? "Retrying…" : "Try again"}
    </Button>
  );
}
