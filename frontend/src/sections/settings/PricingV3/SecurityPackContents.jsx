import PropTypes from "prop-types";
import { Skeleton } from "@mui/material";
import { useCapabilities } from "src/hooks/useCapabilities";
import { joinWithAnd, securityPackFeatureLabels } from "./pricingV2Catalog";

/**
 * What the Security Pack adds. An organization from before the new prices can have
 * some of it already, and pays for the rest only. Asked for again each time: an
 * answer from before a pack was removed still has its features. Only on cloud does
 * the answer tell what an organization has; elsewhere it follows the license.
 * Single sign-on goes on for 14 days after a pack, and the answer does not tell that
 * from a right that stays.
 */
export default function SecurityPackContents({ addon, pricingV2 }) {
  const { data, isFetchedAfterMount, isError, isFetching } = useCapabilities({
    staleTime: 0,
  });
  if (!isFetchedAfterMount && !isError && isFetching) {
    return <Skeleton width="80%" />;
  }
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
    isHeld("saml_sso") &&
      "If you removed the pack in the last 14 days, SAML SSO ends soon unless you add it again.",
  ]
    .filter(Boolean)
    .join(" ");
}

SecurityPackContents.propTypes = {
  addon: PropTypes.object,
  pricingV2: PropTypes.object,
};
