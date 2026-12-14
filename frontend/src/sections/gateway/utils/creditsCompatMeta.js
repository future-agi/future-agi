import {
  balanceTooltip,
  costTooltip,
  formatBalance,
  formatCostCell,
  formatExactCost,
} from "src/sections/gateway/utils/formatters";

export const CREDITS_ANCHOR = "ai-gateway-credits";

export const creditKeys = {
  all: ["gateway-credits"],
  summary: ["gateway-credits", "summary"],
  settings: ["gateway-credits", "settings"],
  entries: (kind) => ["gateway-credits", "entries", kind || "all"],
  statement: (month) => ["gateway-credits", "statement", month],
};

export const formatAmount = formatExactCost;
export const formatAmountCell = formatCostCell;
export const amountTooltip = costTooltip;
export { formatBalance, balanceTooltip };
