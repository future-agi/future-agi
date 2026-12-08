import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import MenuItem from "@mui/material/MenuItem";
import Select from "@mui/material/Select";
import FormControl from "@mui/material/FormControl";
import FormHelperText from "@mui/material/FormHelperText";
import InputLabel from "@mui/material/InputLabel";
import Box from "@mui/material/Box";

import axios, { endpoints } from "src/utils/axios";
import { hasPendingAwsMarketplaceLink } from "src/auth/aws-marketplace-link";

// The link code stays in this region's tab storage and is never sent to
// another region, so say so before the person switches.
const AWS_LINK_REGION_NOTE =
  "Your AWS Marketplace link works only in this region. If you switch, launch the software again from AWS Marketplace.";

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

  const handleChange = (e) => {
    const selected = config.available_regions.find(
      (r) => r.code === e.target.value,
    );
    if (selected && selected.code !== config.region) {
      const { pathname, search, hash } = window.location;
      window.location.href = `${selected.app_url}${pathname}${search}${hash}`;
    }
  };

  return (
    <Box sx={{ mb: 2, ...sx }}>
      <FormControl fullWidth size="small">
        <InputLabel>Data Region</InputLabel>
        <Select
          value={config.region || ""}
          onChange={handleChange}
          label="Data Region"
        >
          {config.available_regions.map((r) => (
            <MenuItem key={r.code} value={r.code}>
              {r.label}
            </MenuItem>
          ))}
        </Select>
        {hasPendingAwsMarketplaceLink() && (
          <FormHelperText>{AWS_LINK_REGION_NOTE}</FormHelperText>
        )}
      </FormControl>
    </Box>
  );
}

RegionSelect.propTypes = {
  sx: PropTypes.object,
};
