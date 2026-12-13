import {
  Box,
  Button,
  Divider,
  Link,
  Typography,
  useTheme,
} from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { useNavigate } from "react-router";
import Iconify from "src/components/iconify";
import Image from "src/components/image";

const FeatureCard = ({
  title = "",
  description,
  imageUrl = "",
  imageUrlDark = "",
  icon = "",
  buttonTitle,
  learnMoreLink,
  actionLink,
}) => {
  const navigate = useNavigate();
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  return (
    <Box
      bgcolor={"background.paper"}
      border={"1px solid"}
      sx={{ borderColor: "divider" }}
      borderRadius={"8px"}
      width={"100%"}
      display={"flex"}
      flexDirection={"column"}
      gap={"16px"}
      overflow={"hidden"}
    >
      {imageUrl ? (
        <Image
          alt={title}
          src={isDark && imageUrlDark ? imageUrlDark : imageUrl}
          sx={{ width: "100%" }}
        />
      ) : (
        <Box
          sx={{
            px: 2,
            pt: 2.5,
            pb: 1.5,
            bgcolor: "background.neutral",
            borderBottom: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
          }}
        >
          <Box
            sx={{
              width: 36,
              height: 36,
              borderRadius: 1,
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              color: "text.primary",
            }}
          >
            <Iconify icon={icon || "solar:widget-linear"} width={20} />
          </Box>
        </Box>
      )}
      <Box
        px={"16px"}
        pb={"16px"}
        sx={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
          gap: "12px",
          flex: 1,
        }}
      >
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: "4px",
          }}
        >
          <Typography
            variant="s2"
            fontWeight={"fontWeightSemiBold"}
            color="text.primary"
          >
            {title}
          </Typography>
          <Typography
            variant="s1"
            fontWeight={"fontWeightRegular"}
            color="text.secondary"
          >
            {description}
          </Typography>
        </Box>
        <Box>
          <Divider />
          <Box
            display={"flex"}
            justifyContent={"space-between"}
            sx={{ alignItems: "center", pt: "16px", gap: 1 }}
          >
            <Link
              underline="none"
              href={learnMoreLink}
              target="_blank"
              rel="noopener noreferrer"
              variant="s1"
              fontWeight={"fontWeightMedium"}
              color="text.primary"
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                px: 1.5,
                py: 0.75,
                "&:hover": {
                  bgcolor: "action.hover",
                },
              }}
            >
              Learn more
            </Link>
            <Button
              color="primary"
              variant="contained"
              onClick={() => navigate(actionLink)}
            >
              {buttonTitle}
            </Button>
          </Box>
        </Box>
      </Box>
    </Box>
  );
};

export default FeatureCard;

FeatureCard.propTypes = {
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  buttonTitle: PropTypes.string.isRequired,
  navigateTo: PropTypes.string,
  imageUrl: PropTypes.string,
  imageUrlDark: PropTypes.string,
  icon: PropTypes.string,
  learnMoreLink: PropTypes.string,
  actionLink: PropTypes.string,
};
