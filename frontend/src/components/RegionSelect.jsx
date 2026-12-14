import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";

import axios, { endpoints } from "src/utils/axios";
import { Ic, Select } from "src/sections/auth/signal/parts";

// Data region: the first field in the log-in and sign-up card. Only on the
// hosted product, and only when more than one region is available. Picking
// another region reloads the same page on that region's site.
export default function RegionSelect({ sx }) {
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
        label="Data region"
        value={config.region || ""}
        icon={Ic.globe(14)}
        options={config.available_regions.map((r) => ({
          value: r.code,
          label: r.label,
        }))}
        onChange={handleChange}
      />
    </div>
  );
}

RegionSelect.propTypes = {
  sx: PropTypes.object,
};
