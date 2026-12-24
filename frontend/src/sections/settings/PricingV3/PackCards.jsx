import React, { useState } from "react";
import PropTypes from "prop-types";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Box, Button, Chip, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import { ConfirmDialog } from "src/components/custom-dialog";
import Section from "src/components/section";
import { PLANS_QUERY_KEY } from "src/hooks/use-plans-and-addons";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import axios, { endpoints } from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import {
  isPaidPack,
  listWithAnd,
  packAvailability,
  packFeatureLabels,
} from "./packs";

const PACKS_QUERY_KEY = ["v2-packs"];
const ADMIN_ONLY =
  "Only an organization Owner or Admin can add or remove a pack.";

function PackCard({ pack, plans, status, statusFailed, onRetry, canEdit }) {
  const queryClient = useQueryClient();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const features = packFeatureLabels(pack);
  const paid = isPaidPack(status) || Number(pack.platform_fee_monthly) > 0;
  const { active, note, action } = packAvailability({
    pack,
    plans,
    status,
    paid,
  });

  const change = useMutation({
    mutationFn: (kind) =>
      axios.post(
        kind === "attach"
          ? endpoints.settings.v2.packAttach(pack.key)
          : endpoints.settings.v2.packDetach(pack.key),
        {},
      ),
    meta: { errorHandled: true },
    onSuccess: (_, kind) =>
      enqueueSnackbar(
        `${pack.display_name} was ${kind === "attach" ? "added" : "removed"}.`,
        { variant: "success" },
      ),
    onError: (_, kind) =>
      enqueueSnackbar(
        `${pack.display_name} was not ${kind === "attach" ? "added" : "removed"}. Try again, or contact support.`,
        { variant: "error" },
      ),
    onSettled: () => {
      setConfirmOpen(false);
      [PACKS_QUERY_KEY, PLANS_QUERY_KEY, ["v2-billing-overview"]].forEach(
        (queryKey) => queryClient.invalidateQueries({ queryKey }),
      );
    },
  });

  return (
    <Section
      variant="panel"
      data-testid={`pack-card-${pack.key}`}
      sx={{
        p: 2.5,
        flex: "1 1 280px",
        maxWidth: 600,
        position: "relative",
        display: "flex",
        flexDirection: "column",
        borderColor: active ? "text.primary" : "divider",
      }}
    >
      {active && (
        <Chip
          label="Active"
          size="small"
          color="primary"
          sx={{ position: "absolute", top: 12, right: 12 }}
        />
      )}
      <Typography variant="subtitle1" fontWeight={600} sx={{ pr: 8 }}>
        {pack.display_name}
      </Typography>
      <Typography variant="h5" fontWeight={600}>
        {paid ? `${fCurrency(pack.platform_fee_monthly)}/mo` : "Free"}
      </Typography>
      {pack.description && (
        <Typography variant="body2" color="text.secondary" mt={1}>
          {pack.description}
        </Typography>
      )}
      {features.length > 0 && (
        <Box component="ul" sx={{ my: 1, pl: 2.5 }}>
          {features.map((label) => (
            <Typography
              key={label}
              component="li"
              variant="body2"
              color="text.secondary"
            >
              {label}
            </Typography>
          ))}
        </Box>
      )}

      <Stack spacing={1} sx={{ mt: "auto", pt: 1.5 }}>
        {statusFailed ? (
          <>
            <Typography variant="caption" color="text.secondary">
              We could not check if this pack is active.
            </Typography>
            <Button variant="outlined" size="small" onClick={onRetry}>
              Try again
            </Button>
          </>
        ) : (
          <>
            {note && (
              <Typography variant="caption" color="text.secondary">
                {note}
              </Typography>
            )}
            {action && !canEdit && (
              <Typography variant="caption" color="text.secondary">
                {ADMIN_ONLY}
              </Typography>
            )}
            {action === "attach" && (
              <Button
                variant="contained"
                color="primary"
                size="small"
                disabled={!canEdit || change.isPending}
                onClick={() => change.mutate("attach")}
              >
                Add {pack.display_name}
              </Button>
            )}
            {action === "detach" && (
              <Button
                variant="outlined"
                color="error"
                size="small"
                disabled={!canEdit || change.isPending}
                onClick={() => setConfirmOpen(true)}
              >
                Remove {pack.display_name}
              </Button>
            )}
          </>
        )}
      </Stack>

      <ConfirmDialog
        open={confirmOpen}
        onClose={() => setConfirmOpen(false)}
        title={`Remove ${pack.display_name}?`}
        content={
          features.length > 0
            ? `This turns off ${listWithAnd(features)} at once, unless your plan or another pack includes it.`
            : "The pack ends at once."
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={change.isPending}
            onClick={() => change.mutate("detach")}
          >
            Remove
          </Button>
        }
      />
    </Section>
  );
}

PackCard.propTypes = {
  pack: PropTypes.shape({
    key: PropTypes.string.isRequired,
    display_name: PropTypes.string,
    description: PropTypes.string,
    platform_fee_monthly: PropTypes.number,
    features: PropTypes.object,
  }).isRequired,
  plans: PropTypes.array,
  status: PropTypes.object,
  statusFailed: PropTypes.bool,
  onRetry: PropTypes.func,
  canEdit: PropTypes.bool,
};

// The packs that our team sets up. The plans reply lists them, but only the
// packs route knows whether this organization has one.
export default function PackCards({ packs, plans }) {
  const { canEdit } = useGatewayAdmin();
  const { data, isError, refetch } = useQuery({
    queryKey: PACKS_QUERY_KEY,
    queryFn: () => axios.get(endpoints.settings.v2.packs),
    select: (res) => res.data?.packs,
    meta: { errorHandled: true },
  });

  return (
    <Stack
      direction="row"
      flexWrap="wrap"
      gap={2}
      mb={4}
      data-testid="plans-packs"
    >
      {packs.map((pack) => (
        <PackCard
          key={pack.key}
          pack={pack}
          plans={plans}
          status={data?.find((p) => p.slug === pack.key)}
          statusFailed={isError && !data}
          onRetry={refetch}
          canEdit={canEdit}
        />
      ))}
    </Stack>
  );
}

PackCards.propTypes = {
  packs: PropTypes.array.isRequired,
  plans: PropTypes.array,
};
