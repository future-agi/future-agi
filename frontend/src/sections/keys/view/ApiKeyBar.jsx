import { Box, Button } from "@mui/material";
import React from "react";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";

const ApiKeyBar = ({ searchQuery, setSearchQuery, handleCreateClick }) => {
  return (
    <Box
      sx={{
        display: "flex",
        gap: 1,
        alignItems: "center",
        justifyContent: "space-between",
      }}
    >
      <FormSearchField
        size="small"
        placeholder="Search"
        sx={{
          // On a phone the search shrinks so the create button stays on screen.
          minWidth: { xs: 0, sm: "250px" },
          flex: { xs: "1 1 auto", sm: "0 0 auto" },
          "& .MuiOutlinedInput-root": { height: "30px" },
        }}
        searchQuery={searchQuery}
        onChange={(e) => setSearchQuery(e.target.value)}
      />
      {handleCreateClick ? (
        <Box sx={{ flexShrink: 0 }}>
          <Button
            onClick={handleCreateClick}
            variant="contained"
            color="primary"
            startIcon={
              <Iconify
                width={20}
                icon="solar:add-linear"
                color="background.paper"
              />
            }
            // A 44px touch target below sm; wider screens keep the theme height.
            sx={{ typography: "s1", minHeight: { xs: 44, sm: 0 } }}
          >
            Create API key
          </Button>
        </Box>
      ) : null}
    </Box>
  );
};

ApiKeyBar.propTypes = {
  searchQuery: PropTypes.string,
  setSearchQuery: PropTypes.func,
  handleCreateClick: PropTypes.func,
};

export default ApiKeyBar;
