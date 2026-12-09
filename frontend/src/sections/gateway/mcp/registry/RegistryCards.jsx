import React from "react";
import PropTypes from "prop-types";

import StackedRowCards from "../../components/StackedRowCards";
import RegistryEntryActions from "./RegistryEntryActions";
import { ReviewStatus } from "./RegistryTable";
import { sourceLabel, transportLabel } from "./registryEntry";

// Below 640px the registry table gives way to stacked cards: the name first,
// the status top right, version, source, description and URL as meta lines,
// Edit and Remove in the 32 px menu.
export default function RegistryCards({ rows, context }) {
  return (
    <StackedRowCards
      aria-label="Registry entries"
      rows={rows}
      getId={(entry) => entry.id}
      renderTitle={(entry) => entry.name}
      renderMeta={(entry) => [
        `${entry.version} · ${sourceLabel(entry)}`,
        entry.description,
        entry.remote_url
          ? `${entry.remote_url} · ${transportLabel(entry.transport)}`
          : null,
      ]}
      renderStatus={(entry) => <ReviewStatus value={entry.review_status} />}
      renderAction={(entry) => (
        <RegistryEntryActions entry={entry} context={context} />
      )}
    />
  );
}

RegistryCards.propTypes = {
  rows: PropTypes.array.isRequired,
  context: PropTypes.object.isRequired,
};
