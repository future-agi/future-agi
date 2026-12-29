import { useRef } from "react";
import PropTypes from "prop-types";
import { Alert, DialogContent, Stack, Typography } from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { PLANS_QUERY_KEY } from "src/hooks/use-plans-and-addons";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";
import { getBillingV2Endpoint } from "src/sections/settings/BillingV2/retentionConstants";
import { endBankPayment, waitForTheBank } from "./bankPayment";
import ExactChargeSummary from "./ExactChargeSummary";
import { isRefusal, refusalReason, useExactCharge } from "./exactCharge";
import { savePurchase } from "./planPurchase";
import { firstYearlyPayment } from "./yearlyChange";

const CHARGE_ID = "yearly-change-exact-charge";

const NO_DATE =
  "The day of the first yearly payment cannot be shown right now, so this cannot be confirmed. Please try again in a few minutes.";

const UNSURE =
  "We could not find out whether the change went through. Close this window and check your plan before you try again.";

/** Changes the current plan from monthly to yearly payment, after the person
 * has seen what is charged now and on which day the whole yearly price is. */
export default function YearlyChangeDialog({ planKey, planName, onClose }) {
  const queryClient = useQueryClient();
  const request = { plan: planKey, billing_interval: "annual" };
  const { charge, isLoading, problem, ...amount } = useExactCharge({
    url: getBillingV2Endpoint("planPreview"),
    request,
    enabled: true,
  });
  const firstPayment = firstYearlyPayment(charge);
  // A second click comes before the button is drawn as switched off.
  const isSent = useRef(false);

  const reloadPlan = () => {
    queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
    queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
    queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
  };

  const change = useMutation({
    mutationFn: async () => {
      const res = await axios.post(
        endpoints.settings.v2.upgradeToPayg,
        request,
      );
      return res?.data?.result;
    },
    // The window itself says what went wrong.
    meta: { errorHandled: true },
    onSuccess: (result, day) => {
      const bought = { plan: planKey, interval: "annual", before: planKey };
      // The bank wants a confirmation, or there is no card: Stripe's page.
      if (result?.checkout_url && result.requires_action) {
        waitForTheBank(result.checkout_url, bought);
        onClose();
        return;
      }
      if (result?.checkout_url) {
        savePurchase(bought);
        window.location.href = result.checkout_url;
        return;
      }
      if (result?.requires_action) {
        enqueueSnackbar(
          result.message || "Your bank needs you to confirm this payment.",
          { variant: "warning" },
        );
      } else {
        endBankPayment(result);
        enqueueSnackbar(
          `You now pay for ${planName} by the year. The first yearly payment is on ${day}.`,
          { variant: "success" },
        );
      }
      reloadPlan();
      onClose();
    },
    onError: reloadPlan,
    onSettled: () => {
      isSent.current = false;
    },
  });
  const confirm = () => {
    if (isSent.current) return;
    isSent.current = true;
    change.mutate(firstPayment);
  };

  const isUnsure = change.isError && !isRefusal(change.error);

  return (
    <CustomDialog
      open
      onClose={onClose}
      title={`Pay for ${planName} by the year`}
      actionButton="Change to yearly payment"
      actionDescribedBy={CHARGE_ID}
      onClickAction={confirm}
      isData={Boolean(firstPayment) && !isUnsure}
      loading={change.isPending || isLoading}
      preTitleIcon="solar:calendar-linear"
    >
      <DialogContent sx={{ px: 0 }}>
        <Stack spacing={1.5} py={1}>
          <Typography variant="body2" color="text.secondary">
            {`Your plan stays ${planName}. You pay its fixed price once a year instead of every month.`}
          </Typography>
          <ExactChargeSummary
            id={CHARGE_ID}
            charge={firstPayment ? charge : null}
            isChanged={amount.isChanged}
            isLoading={isLoading}
            problem={charge && !firstPayment ? NO_DATE : problem}
            onAskAgain={amount.askAgain}
            onShowChanged={amount.showChanged}
            every="year"
            nextOn={firstPayment}
          />
          {change.isError && (
            <Alert severity="error">
              {isUnsure
                ? UNSURE
                : refusalReason(change.error) ||
                  "The change was refused, and nothing has been charged."}
            </Alert>
          )}
        </Stack>
      </DialogContent>
    </CustomDialog>
  );
}

YearlyChangeDialog.propTypes = {
  planKey: PropTypes.string.isRequired,
  planName: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
