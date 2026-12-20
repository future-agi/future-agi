import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { REVIEW_COPY } from "./designReview.constants";

function ImpactList({ heading, items }) {
  if (!items.length) return null;
  return (
    <Box>
      <Typography
        sx={{ typography: "s2", fontWeight: 600, color: "text.primary", mb: 0.5 }}
      >
        {heading}
      </Typography>
      <Box
        component="ul"
        sx={{ m: 0, pl: 2.25, display: "flex", flexDirection: "column", gap: 0.5 }}
      >
        {items.map((item) => (
          <Typography
            key={item.key}
            component="li"
            sx={{ typography: "s2", color: "text.secondary" }}
          >
            {item.label}
          </Typography>
        ))}
      </Box>
    </Box>
  );
}

ImpactList.propTypes = {
  heading: PropTypes.string.isRequired,
  items: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
};

function RemoveImpactContent({ impact }) {
  const tools = impact.tools || [];
  const rules = impact.rules || [];
  const useCases = impact.use_cases || [];
  const hasAffected = tools.length > 0 || rules.length > 0 || useCases.length > 0;

  return (
    <Stack spacing={1.5}>
      {impact.agentCalled && (
        <Typography sx={{ typography: "s2", color: "text.primary" }}>
          {REVIEW_COPY.agentStillCalls}
        </Typography>
      )}
      <ImpactList
        heading={REVIEW_COPY.removeAffectedTools(tools.length)}
        items={tools.map((tool, index) => ({
          key: String(tool.id ?? tool.index ?? `${tool.name}-${index}`),
          label: `${tool.name} — ${tool.reason}`,
        }))}
      />
      <ImpactList
        heading={REVIEW_COPY.removeAffectedRules(rules.length)}
        items={rules.map((rule, index) => ({
          key: String(rule.id ?? rule.index ?? `${rule.text}-${index}`),
          label: rule.text,
        }))}
      />
      <ImpactList
        heading={REVIEW_COPY.removeAffectedUseCases(useCases.length)}
        items={useCases.map((useCase, index) => ({
          key: String(
            useCase.id ?? useCase.index ?? `${useCase.text}-${index}`,
          ),
          label: useCase.text,
        }))}
      />
      {hasAffected && (
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {REVIEW_COPY.removeImpactFootnote}
        </Typography>
      )}
    </Stack>
  );
}

RemoveImpactContent.propTypes = {
  impact: PropTypes.shape({
    tools: PropTypes.array.isRequired,
    rules: PropTypes.array.isRequired,
    use_cases: PropTypes.array,
    agentCalled: PropTypes.bool,
  }).isRequired,
};

export default function RemoveImpactDialog({
  pending,
  busy,
  onClose,
  onConfirm,
}) {
  return (
    <ConfirmDialog
      open={Boolean(pending)}
      onClose={onClose}
      title={pending ? REVIEW_COPY.removeTitle(pending.name) : ""}
      content={pending ? <RemoveImpactContent impact={pending.impact} /> : ""}
      action={
        <Button
          variant="contained"
          color="error"
          disabled={busy}
          onClick={() => onConfirm(pending)}
        >
          {REVIEW_COPY.removeAnyway}
        </Button>
      }
    />
  );
}

RemoveImpactDialog.propTypes = {
  pending: PropTypes.shape({
    name: PropTypes.string.isRequired,
    impact: PropTypes.shape({
      tools: PropTypes.array.isRequired,
      rules: PropTypes.array.isRequired,
      use_cases: PropTypes.array,
      agentCalled: PropTypes.bool,
    }).isRequired,
  }),
  busy: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
