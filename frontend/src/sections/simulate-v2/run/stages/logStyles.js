import { keyframes } from "@mui/material";

const pulse = keyframes`
  0%, 100% { opacity: 1; }
  50%      { opacity: 0.3; }
`;

export const livePulse = `${pulse} 1.4s ease-in-out infinite`;
