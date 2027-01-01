import React, { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  Dialog,
  DialogContent,
  DialogTitle,
  Grid,
  IconButton,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Typography,
  useTheme,
} from "@mui/material";
import Section from "src/components/section";
import { LoadingScreen } from "src/components/loading-screen";
import PropTypes from "prop-types";
import Iconify from "../iconify";
import { Events, trackEvent } from "src/utils/Mixpanel";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { LoadingButton } from "@mui/lab";
import { useNavigate } from "react-router";
import logger from "src/utils/logger";
import { formatFeatures } from "src/utils/planFormatters";
import { usePlansAndAddons } from "src/hooks/use-plans-and-addons";
import { ENTERPRISE_SALES_URL } from "src/sections/settings/PricingV3/salesPlan";

const PLAN_TYPES = {
  FREE: "free",
  PRO: "payg",
  CUSTOM: "custom",
};

// Tiers only the new plans have. "enterprise" is also an old add-on.
const NEW_PLAN_KEYS = ["developer", "team", "business"];

const planData = {
  [PLAN_TYPES.FREE]: {
    name: "Free plan",
    icon: "circle",
    // eslint-disable-next-line no-restricted-syntax -- ds: illustration (plan tier icon)
    iconColor: "#ff6384", // Pink/red color based on the image
    tagline: "For individuals and early stage start-ups",
    price: 0,
    isCurrentPlan: true,
    footerText: "Advanced features with higher limits and SLAs",
  },
  [PLAN_TYPES.PRO]: {
    name: "Pay-as-you-go",
    icon: "circle",
    iconColor: "divider", // Gray color based on the image
    tagline: "For fast growing organizations",
    isCurrentPlan: false,
    includes: PLAN_TYPES.FREE,
    includesLowerTier: true,
    footerText: "Advanced features with higher limits and SLAs",
  },
  [PLAN_TYPES.CUSTOM]: {
    name: "Custom plan",
    icon: "diamond",
    // eslint-disable-next-line no-restricted-syntax -- ds: illustration (plan tier icon)
    iconColor: "#9c27b0", // Purple color based on the image
    tagline: "For large organization",
    price: "",
    isCurrentPlan: false,
    includesLowerTier: true,
    includes: "Pro",
    footerText: "Premium features with higher usage limit",
    hasContactButton: true,
  },
};

function PlanCard({
  name,
  icon,
  tagline,
  price,
  plan,
  includes,
  includesLowerTier,
  features,
  theme,
  hasContactButton,
  currentPlan,
  redirectToPlan,
}) {
  const [isLoadingButton, setIsLoadingButton] = useState(false);
  const isPaygPlan = plan === PLAN_TYPES.PRO;

  const handleContactSales = () => {
    trackEvent(Events.contactSalesClicked);
  };

  const handleUpgradeClick = async () => {
    setIsLoadingButton(true);
    try {
      const response = await axios.post(endpoints.settings.v2.upgradeToPayg);
      const checkoutUrl = response?.data?.result?.checkout_url;

      if (checkoutUrl) {
        window.location.href = checkoutUrl;
      } else {
        enqueueSnackbar("Failed to create checkout session", {
          variant: "error",
        });
      }
    } catch (err) {
      logger.error("Failed to create checkout session:", err);
      enqueueSnackbar("Failed to create checkout session", {
        variant: "error",
      });
    } finally {
      setIsLoadingButton(false);
    }
  };

  return (
    <Section
      variant="panel"
      sx={{ p: 2, height: "100%", display: "flex", flexDirection: "column" }}
    >
      <Box
        sx={{ display: "flex", flexDirection: "column", alignItems: "start" }}
      >
        <Box
          component="img"
          alt="star"
          src={`/assets/rateLimit/${icon}.svg`}
          sx={{ width: 40, minWidth: 40 }}
        />

        <Box>
          <Typography
            variant="subtitle1"
            mt={0.5}
            fontSize={"14px"}
            fontWeight="600"
            sx={{ minWidth: "fit-content", display: "flex", gap: 1 }}
          >
            {name}
            {plan == currentPlan && (
              <Chip
                size="small"
                variant="soft"
                label="Your current plan"
                color="success"
                sx={
                  {
                    // padding: "2px 0px",
                    // background: theme?.palette?.purple?.o10,
                    // color: theme?.palette?.purple[500],
                  }
                }
              />
            )}
          </Typography>

          {tagline && (
            <Typography
              variant="caption"
              sx={{
                background: `linear-gradient(to right, ${theme.palette.primary.main}, ${theme.palette.pink[500]})`,
                WebkitBackgroundClip: "text",
                color: "transparent",
                fontSize: "11px",
                fontWeight: 400,
              }}
            >
              {tagline}
            </Typography>
          )}
        </Box>
      </Box>
      <Box sx={{ borderBottom: "1px solid", borderColor: "divider", pb: 1 }}>
        {plan != PLAN_TYPES.CUSTOM && !isPaygPlan && (
          <Typography
            variant="h5"
            sx={{ fontSize: "14px" }}
            color={"text.primary"}
            fontWeight={600}
          >
            ${price}
            <Typography
              component="span"
              variant="body2"
              sx={{ fontSize: "11px" }}
              fontWeight={400}
              color="text.primary"
            >
              /monthly
            </Typography>
          </Typography>
        )}

        {isPaygPlan && (
          <Box>
            <Typography
              variant="h5"
              sx={{ fontSize: "14px" }}
              color={"text.primary"}
              fontWeight={600}
            >
              Usage-based
            </Typography>
            <Typography
              variant="body2"
              sx={{ fontSize: "11px" }}
              fontWeight={400}
              color="text.primary"
            >
              No monthly platform fee
            </Typography>
          </Box>
        )}

        {plan == PLAN_TYPES.CUSTOM && (
          <Typography
            variant="subtitle1"
            mt={0.5}
            fontSize={"14px"}
            color={"text.primary"}
            fontWeight={600}
          >
            Custom
          </Typography>
        )}
      </Box>

      {includesLowerTier && (
        <Typography
          variant="subtitle2"
          fontSize={"11px"}
          color={"text.primary"}
          fontWeight={600}
          sx={{ mt: 1 }}
        >
          Everything in {includes}, Plus:
        </Typography>
      )}

      <Box>
        <List dense>
          {features?.length > 0 &&
            features.map((feature, index) => (
              <ListItem sx={{ gap: 1 }} key={index} disableGutters>
                <ListItemIcon sx={{ minWidth: "16px", margin: "0px" }}>
                  <Iconify
                    icon="qlementine-icons:check-tick-16"
                    color="success.main"
                  />
                </ListItemIcon>
                <ListItemText primary={feature} />
              </ListItem>
            ))}
        </List>
      </Box>

      {hasContactButton && (
        <Button
          variant="contained"
          fullWidth
          color="primary"
          component="a"
          href={ENTERPRISE_SALES_URL}
          target="_blank"
          rel="noopener noreferrer"
          onClick={handleContactSales}
          sx={{
            mt: 3,
          }}
        >
          Contact us
        </Button>
      )}

      {currentPlan == PLAN_TYPES.FREE && plan == PLAN_TYPES.PRO && (
        <LoadingButton
          variant="contained"
          fullWidth
          color="primary"
          onClick={handleUpgradeClick}
          loading={isLoadingButton}
          sx={{
            mt: 3,
          }}
        >
          Upgrade to PAYG
        </LoadingButton>
      )}

      {((currentPlan == PLAN_TYPES.FREE && plan == PLAN_TYPES.PRO) ||
        currentPlan == PLAN_TYPES.PRO) && (
        <Typography
          component="div"
          fontSize={"11px"}
          sx={{
            mt: 0.5,
          }}
        >
          Pay-as-you-go unlocks higher limits and usage-based billing
          <ButtonBase
            component="span"
            onClick={() => redirectToPlan()}
            sx={{
              font: "inherit",
              fontWeight: 500,
              textDecoration: "underline",
              verticalAlign: "baseline",
            }}
          >
            check annual plans
          </ButtonBase>
        </Typography>
      )}
    </Section>
  );
}

PlanCard.propTypes = {
  name: PropTypes.string,
  icon: PropTypes.string,
  tagline: PropTypes.string,
  price: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  plan: PropTypes.string,
  includes: PropTypes.string,
  includesLowerTier: PropTypes.bool,
  features: PropTypes.array,
  currentPlan: PropTypes.string,
  redirectToPlan: PropTypes.func,
  theme: PropTypes.object,
  hasContactButton: PropTypes.bool,
};

const PricingDialog = ({ open, onClose, title, description }) => {
  const theme = useTheme();
  const navigate = useNavigate();

  const { data: result, isLoading: plansLoading } = usePlansAndAddons(open);

  const plansByKey = [
    ...(result?.tiers || []),
    ...(result?.addons || []),
  ].reduce((acc, plan) => {
    acc[plan.key] = plan;
    return acc;
  }, {});

  // Without a reply the plan is unknown: never assume Free, whose button starts
  // the old Pay-as-you-go checkout.
  const currentPlan = result ? result.current_plan || PLAN_TYPES.FREE : null;
  const hasNewPlans = (result?.tiers || []).some((tier) =>
    NEW_PLAN_KEYS.includes(tier?.key),
  );
  const showOldPlans = Boolean(result) && !hasNewPlans;
  const newPlanNames = hasNewPlans
    ? result.tiers.map((tier) => tier.display_name).filter(Boolean)
    : [];
  // The old cards carry their own link for Free and Pay-as-you-go.
  const showSeePlans =
    !showOldPlans || !Object.values(PLAN_TYPES).includes(currentPlan);
  const data = {
    ...plansByKey,
    [PLAN_TYPES.CUSTOM]:
      result?.customDetails || plansByKey.enterprise || plansByKey.scale,
  };
  const businessMonthlyPrice =
    plansByKey[PLAN_TYPES.PRO]?.platform_fee_monthly || 0;

  const redirectToPlan = () => {
    onClose();
    navigate("/dashboard/settings/pricing");
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{
        sx: {
          borderRadius: "12px",
          width: "100%",
          minHeight: "fit-content",
          position: "fixed",
          maxWidth: 960,
          pb: 2,
        },
      }}
    >
      <DialogTitle sx={{ display: "flex", flexDirection: "column", pb: 0 }}>
        <Box
          sx={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "start",
          }}
        >
          <Typography
            variant="body2"
            fontSize="14px"
            color="text.primary"
            fontWeight="600"
          >
            {title}
          </Typography>
          <IconButton
            onClick={onClose}
            size="small"
            aria-label="close"
            sx={{
              margin: "0px",
              color: "text.primary",
            }}
          >
            <Iconify icon="solar:close-linear" />
          </IconButton>
        </Box>
        <Typography
          variant="body2"
          fontSize={"11px"}
          color="text.secondary"
          sx={{ mb: 1 }}
        >
          {description}
        </Typography>
      </DialogTitle>

      {plansLoading ? (
        <LoadingScreen
          variant="orbit"
          sx={{ p: 2, minHeight: "30.4rem", borderRadius: "12px" }}
        />
      ) : (
        <DialogContent>
          {showSeePlans && (
            <Section variant="panel" sx={{ p: 2, mb: 1.5 }}>
              <Typography variant="body2" sx={{ mb: 2 }}>
                {newPlanNames.length > 0
                  ? `Compare ${newPlanNames.join(", ")} and choose the plan that fits your usage.`
                  : "Compare the plans and choose the one that fits your usage."}
              </Typography>
              <Button
                variant="contained"
                color="primary"
                onClick={redirectToPlan}
              >
                See plans
              </Button>
            </Section>
          )}
          <Grid container spacing={1.5}>
            {showOldPlans && (
              <>
                <Grid item xs={12} md={4}>
                  <PlanCard
                    {...planData[PLAN_TYPES?.FREE]}
                    features={formatFeatures(
                      data?.[PLAN_TYPES?.FREE]?.features,
                    )}
                    currentPlan={currentPlan}
                    plan={PLAN_TYPES?.FREE}
                    redirectToPlan={redirectToPlan}
                    icon="star"
                    theme={theme}
                  />
                </Grid>

                <Grid item xs={12} md={4}>
                  <PlanCard
                    {...planData[PLAN_TYPES?.PRO]}
                    price={businessMonthlyPrice}
                    features={formatFeatures(data?.[PLAN_TYPES?.PRO]?.features)}
                    currentPlan={currentPlan}
                    plan={PLAN_TYPES?.PRO}
                    redirectToPlan={redirectToPlan}
                    icon="target"
                    theme={theme}
                  />
                </Grid>
              </>
            )}

            <Grid item xs={12} md={showOldPlans ? 4 : 12}>
              <PlanCard
                {...planData[PLAN_TYPES?.CUSTOM]}
                includesLowerTier={showOldPlans}
                features={formatFeatures(data?.[PLAN_TYPES?.CUSTOM]?.features)}
                currentPlan={currentPlan}
                plan={PLAN_TYPES?.CUSTOM}
                redirectToPlan={redirectToPlan}
                icon="daimond"
                theme={theme}
              />
            </Grid>
          </Grid>
        </DialogContent>
      )}
    </Dialog>
  );
};

PricingDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  title: PropTypes.string,
  description: PropTypes.string,
};

export default PricingDialog;
