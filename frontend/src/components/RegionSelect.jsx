import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import axios, { endpoints } from "src/utils/axios";
import { Ic, Select } from "src/sections/auth/signal/parts";
import { hasPendingAwsMarketplaceLink } from "src/auth/aws-marketplace-link";
import { useAuthTranslate } from "src/locales/use-locales";

// The link code stays in this region's tab storage and is never sent to
// another region, so say so before the person switches.
const AWS_LINK_REGION_NOTE =
  "Your AWS Marketplace link works only in this region. If you switch, launch the software again from AWS Marketplace.";

// Data region: the first field in the log-in and sign-up card. Only on the
// hosted product, and only when more than one region is available. Picking
// another region reloads the same page on that region's site.
export default function RegionSelect({ sx }) {
  const { t } = useAuthTranslate();
  const [config, setConfig] = useState(null);

  useEffect(() => {
    axios
      .get(endpoints.auth.config)
      .then(({ data }) => setConfig(data.result))
      .catch(() => {});
  }, []);

  if (
    !config?.cloud ||
    !config.available_regions?.length ||
    config.available_regions.length <= 1
  )
    return null;

  const handleChange = (code) => {
    const selected = config.available_regions.find((r) => r.code === code);
    if (selected && selected.code !== config.region) {
      const { pathname, search, hash } = window.location;
      window.location.href = `${selected.app_url}${pathname}${search}${hash}`;
    }
  };

  return (
    <div style={sx}>
      <Select
        label={t("auth.dataRegion", { defaultValue: "Data region" })}
        value={config.region || ""}
        icon={Ic.globe(14)}
        options={config.available_regions.map((r) => ({
          value: r.code,
          label: r.label,
        }))}
        onChange={handleChange}
      />
      {hasPendingAwsMarketplaceLink() && (
        <p className="sg-foot">
          {t("auth.awsLinkRegionNote", { defaultValue: AWS_LINK_REGION_NOTE })}
        </p>
      )}
    </div>
  );
}

RegionSelect.propTypes = {
  sx: PropTypes.object,
};
