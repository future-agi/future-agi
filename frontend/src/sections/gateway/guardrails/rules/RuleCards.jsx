import React from "react";
import PropTypes from "prop-types";
import Skeleton from "@mui/material/Skeleton";

import StackedRowCards from "../../components/StackedRowCards";
import { KIND_LABELS, STAGE_LABELS } from "../catalog";
import { actionName } from "../catalog/actions";
import { EMPTY } from "../../utils/formatters";

const count = (value) =>
  value === undefined || value === null
    ? EMPTY
    : Number(value).toLocaleString();

/**
 * The guardrail rules below 640px (shell contract section 5): one stacked
 * card per rule. The rule leads, its On switch (or Set up, or the stored
 * state, whatever the grid's last column shows) sits top right, and meta
 * lines read the check, its type and where it runs, action and threshold,
 * then the last 7 days. A tap or Enter opens the rule's drawer.
 * `StatusControl` is the grid's own status cell, so both layouts act alike.
 */
export default function RuleCards({ rows, onOpen, StatusControl }) {
  return (
    <StackedRowCards
      aria-label="Guardrail rules"
      rows={rows || []}
      getId={(r) => r.id}
      onOpen={onOpen}
      renderTitle={(r) => r.label}
      renderMeta={(r) =>
        [
          [KIND_LABELS[r.kind] || r.kind, STAGE_LABELS[r.stage] || r.stage]
            .filter(Boolean)
            .join(" · "),
          [
            `Action ${actionName(r.action)}`,
            // A 0 threshold acts on a match at any score: nothing to say on
            // the card (the drawer shows the setting).
            r.threshold === null ||
            r.threshold === undefined ||
            Number(r.threshold) === 0
              ? null
              : `Threshold ${Number(r.threshold).toFixed(2)}`,
          ]
            .filter(Boolean)
            .join(" · "),
          // A failure is reported once above the list.
          r.statsState === "error" ? null : r.statsState === "loading" ? (
            <Skeleton width={160} aria-label="Loading activity" />
          ) : (
            `${count(r.triggers)} matches · ${count(r.blocked)} blocked (7 days)`
          ),
        ].filter(Boolean)
      }
      renderStatus={(r) => (StatusControl ? <StatusControl data={r} /> : null)}
    />
  );
}

RuleCards.propTypes = {
  rows: PropTypes.array,
  onOpen: PropTypes.func.isRequired,
  StatusControl: PropTypes.elementType,
};
