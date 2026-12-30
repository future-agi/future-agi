import React from "react";

import StatusBadge from "src/components/status-badge";

import { OMEGA_PRODUCT, PRODUCT_BADGE } from "../../shell/rollout";

// The Hub's label in its page header. It stands in the Hub's own row (the tab
// row, or the back link on a page without one), never beside a page's title:
// there it would seem to speak of the entry or the publisher.
export default function HubPreviewBadge() {
  return (
    <StatusBadge
      data-testid="hub-preview-badge"
      role="info"
      variant="badge"
      label={PRODUCT_BADGE[OMEGA_PRODUCT.HUB]}
      dot={false}
      sx={{ flexShrink: 0 }}
    />
  );
}
