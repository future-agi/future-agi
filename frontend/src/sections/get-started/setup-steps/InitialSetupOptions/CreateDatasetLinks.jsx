import ExternalContentFrame from "src/components/external-content/ExternalContentFrame";
import { Box, Button, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useState } from "react";
import GetStartedDemoVideo from "../../GetStartedDemoVideo";

const CreateDatasetLinks = ({
  links = [],
  heading,
  descriptions,
  buttonTitle,
  buttonAction = () => {},
  // The walkthrough frame's height as a share of its width.
  videoPaddingBottom = "47.400%",
}) => {
  const [showDemoModal, setShowDemoModal] = useState(null);

  const handleClose = () => {
    setShowDemoModal(null);
  };

  return (
    <Box
      sx={{
        flex: 1,
        overflowY: "auto",
        display: "flex",
        gap: "16px",
        flexDirection: "column",
        justifyContent: "space-between",
      }}
    >
      <Box
        sx={{
          display: "flex",
          gap: "2px",
          flexDirection: "column",
          "& > ul > li::marker": {
            fontSize: "11px",
            color: "text.disabled",
          },
        }}
      >
        <Typography
          variant="s2"
          fontWeight={"fontWeightMedium"}
          color="text.primary"
        >
          {heading}
        </Typography>
        <Box
          component="ul"
          sx={{
            pl: "20px",
            m: 0,
            display: "flex",
            flexDirection: "column",
            gap: "4px",
          }}
        >
          {descriptions?.map((item, index) => (
            <Typography
              key={index}
              component="li"
              variant="s2"
              fontWeight={"fontWeightRegular"}
              color="text.secondary"
            >
              {item}
            </Typography>
          ))}
        </Box>
      </Box>
      <Box>
        <Box
          sx={{
            marginY: "16px",
            display: "flex",
            gap: "8px",
            flexDirection: "column",
          }}
        >
          {links.map((item, index) => {
            return (
              <Button
                variant="text"
                size="small"
                key={index}
                onClick={() => setShowDemoModal(item)}
                sx={{ alignSelf: "flex-start" }}
              >
                {item.title}
              </Button>
            );
          })}
        </Box>
        <Button
          color="primary"
          variant="contained"
          sx={{ maxWidth: "max-content" }}
          onClick={buttonAction}
        >
          {buttonTitle}
        </Button>
      </Box>
      <GetStartedDemoVideo
        showDemoModal={Boolean(showDemoModal)}
        handleClose={handleClose}
        headingTitle={showDemoModal?.title}
        showAction={false}
        videoComponent={
          <div
            style={{
              position: "relative",
              paddingBottom: `calc(${videoPaddingBottom} + 41px)`,
              height: 0,
              width: "100%",
            }}
          >
            <ExternalContentFrame
              src={showDemoModal?.link.replace("share", "embed")}
              title={showDemoModal?.title}
              frameBorder="0"
              loading="lazy"
              allow="clipboard-write"
              allowFullScreen
              style={{
                position: "absolute",
                top: 0,
                left: 0,
                width: "100%",
                height: "100%",
                colorScheme: "light",
              }}
            />
          </div>
        }
      />
    </Box>
  );
};

export default CreateDatasetLinks;

CreateDatasetLinks.propTypes = {
  links: PropTypes.array,
  heading: PropTypes.string,
  descriptions: PropTypes.array,
  buttonTitle: PropTypes.string,
  buttonAction: PropTypes.func,
  videoPaddingBottom: PropTypes.string,
};
