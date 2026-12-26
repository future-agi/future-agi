import PropTypes from "prop-types";
import { joinWithAnd, securityPackFeatureLabels } from "./pricingV2Catalog";
import useSingleSignOn from "./useSingleSignOn";

/**
 * What ends when the Security Pack is removed. An organization that had a feature
 * before the pack, or has it from another one, keeps it (`staying`, by the server).
 * Single sign-on that is in use goes on for some days: SingleSignOnNotice says so.
 */
export default function SecurityPackEnds({ addon, pricingV2, staying }) {
  const isSignOnInUse = useSingleSignOn();
  const labels = (only) =>
    joinWithAnd(securityPackFeatureLabels(addon, pricingV2, only));
  const ending = labels(
    (key) =>
      !staying.includes(key) &&
      !(key === "saml_sso" && isSignOnInUse !== false),
  );
  const kept = labels((key) => staying.includes(key));

  return [
    ending && `Removing Security Pack turns off ${ending} immediately.`,
    kept && `Your organization keeps ${kept}.`,
    "Unused time is prorated on your next invoice.",
  ]
    .filter(Boolean)
    .join(" ");
}

SecurityPackEnds.propTypes = {
  addon: PropTypes.object,
  pricingV2: PropTypes.object,
  staying: PropTypes.arrayOf(PropTypes.string).isRequired,
};
