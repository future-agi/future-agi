import PropTypes from "prop-types";
import { useCapabilities } from "src/hooks/useCapabilities";
import { joinWithAnd, securityPackFeatureLabels } from "./pricingV2Catalog";

/**
 * What the Security Pack adds. An organization from before the new prices can have
 * some of it already, and pays for the rest only. Asked for again each time: an
 * answer from before a pack was removed still has its features. Only on cloud does
 * the answer tell what an organization has; elsewhere it follows the license.
 */
export default function SecurityPackContents({ addon, pricingV2 }) {
  const { data, isFetchedAfterMount, isError } = useCapabilities({
    staleTime: 0,
  });
  const isKnown =
    isFetchedAfterMount && !isError && data?.display_mode === "cloud";
  const isHeld = (key) => isKnown && data?.features?.[key]?.allowed === true;
  const labels = (only) =>
    joinWithAnd(securityPackFeatureLabels(addon, pricingV2, only));
  const held = labels(isHeld);
  const added = labels((key) => !isHeld(key));

  if (!held) return `Turns on ${added}.`;
  return [
    `Your organization already has ${held}.`,
    added && `The Security Pack adds ${added}.`,
  ]
    .filter(Boolean)
    .join(" ");
}

SecurityPackContents.propTypes = {
  addon: PropTypes.object,
  pricingV2: PropTypes.object,
};
