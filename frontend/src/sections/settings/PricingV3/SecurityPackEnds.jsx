import PropTypes from "prop-types";
import {
  joinWithAnd,
  securityPackFeatureLabels,
  securityPackKeeps,
} from "./pricingV2Catalog";
import useSingleSignOn from "./useSingleSignOn";

/**
 * What ends when the Security Pack is removed. An organization that had a feature
 * before the pack, or has it from another one, keeps it (`staying`, by the server).
 * Single sign-on that is in use goes on for some days: SingleSignOnNotice says so.
 */
export default function SecurityPackEnds({ addon, pricingV2, staying }) {
  const isSignOnInUse = useSingleSignOn();
  const ending = joinWithAnd(
    securityPackFeatureLabels(
      addon,
      pricingV2,
      (key) =>
        !staying.includes(key) &&
        !(key === "saml_sso" && isSignOnInUse !== false),
    ),
  );

  return [
    ending && `Removing Security Pack turns off ${ending} immediately.`,
    securityPackKeeps(addon, pricingV2, staying),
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
