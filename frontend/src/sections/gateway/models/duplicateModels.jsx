import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

function collectDuplicateModels(providers, modelMap) {
  const byModel = new Map();
  if (Array.isArray(providers)) {
    for (const provider of providers) {
      if (provider?.pushed === false) continue;
      const name = provider?.id || provider?.name || provider?.provider;
      const models = Array.isArray(provider?.models) ? provider.models : [];
      if (!name) continue;
      for (const model of models) {
        const key = typeof model === "string" ? model.trim() : "";
        if (!key) continue;
        if (!byModel.has(key)) byModel.set(key, new Set());
        byModel.get(key).add(name);
      }
    }
  } else if (modelMap && typeof modelMap === "object") {
    for (const [model, targets] of Object.entries(modelMap)) {
      if (Array.isArray(targets) && targets.length > 1) {
        byModel.set(model, new Set(targets));
      }
    }
  }
  return [...byModel.entries()]
    .filter(([, set]) => set.size > 1)
    .map(([model, set]) => ({
      model,
      providers: [...set].sort(),
      unsortedProviders: [...set],
    }));
}

function joinList(items) {
  if (items.length <= 1) return items[0] || "";
  if (items.length === 2) return `${items[0]} and ${items[1]}`;
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

export default function DuplicateModelNotice({ providers, modelMap }) {
  const duplicates = collectDuplicateModels(providers, modelMap);
  if (duplicates.length === 0) return null;

  const preview = duplicates
    .slice(0, 3)
    .map((d) => `${d.model} (${d.unsortedProviders.join(", ")})`)
    .join("; ");
  const extra =
    duplicates.length > 3 ? ` and ${duplicates.length - 3} more` : "";

  return (
    <Alert severity="info" data-testid="duplicate-model-notice">
      <AlertTitle>
        {duplicates.length === 1
          ? "1 model is served by multiple providers"
          : `${duplicates.length} models are served by multiple providers`}
      </AlertTitle>
      <Box>
        {preview}
        {extra}. Routing rules or provider priority determine which provider
        handles unprefixed requests.
      </Box>
      {duplicates.map(({ model, providers: sorted }) => {
        const mapped = modelMap?.[model];
        const hasValidMap = typeof mapped === "string" && mapped.length > 0;
        return (
          <Typography key={model} variant="body2" sx={{ mt: 0.5 }}>
            {`"${model}" is listed by ${joinList(sorted)}. `}
            {hasValidMap
              ? `Your Model Map entry sends a plain "${model}" to ${mapped}. `
              : `A plain "${model}" reaches ${sorted[0]}, the provider whose id sorts first. `}
            {`To pick a provider, send "<provider>/<model>" (for example "${sorted[1]}/${model}"), or add an entry under Gateway settings \u203a Org config \u203a Model Map.`}
          </Typography>
        );
      })}
    </Alert>
  );
}

DuplicateModelNotice.propTypes = {
  providers: PropTypes.arrayOf(PropTypes.object),
  modelMap: PropTypes.object,
};
