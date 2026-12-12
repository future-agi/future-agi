import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";

function collectDuplicateModels(providers, modelMap) {
  const byModel = new Map();
  if (Array.isArray(providers)) {
    for (const provider of providers) {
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
    .map(([model, set]) => ({ model, providers: [...set] }));
}

export default function DuplicateModelNotice({ providers, modelMap }) {
  const duplicates = collectDuplicateModels(providers, modelMap);
  if (duplicates.length === 0) return null;

  const preview = duplicates
    .slice(0, 3)
    .map((d) => `${d.model} (${d.providers.join(", ")})`)
    .join("; ");
  const extra =
    duplicates.length > 3 ? ` and ${duplicates.length - 3} more` : "";

  return (
    <Alert severity="info">
      <AlertTitle>
        {duplicates.length === 1
          ? "1 model is served by multiple providers"
          : `${duplicates.length} models are served by multiple providers`}
      </AlertTitle>
      {preview}
      {extra}. Routing rules or provider priority determine which provider
      handles unprefixed requests.
    </Alert>
  );
}

DuplicateModelNotice.propTypes = {
  providers: PropTypes.arrayOf(PropTypes.object),
  modelMap: PropTypes.object,
};
