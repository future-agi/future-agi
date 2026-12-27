#!/usr/bin/env bash
# scripts/update-litellm-pricing.sh
# Refreshes the bundled model pricing from litellm, for the gateway and the
# collector alike. Run from agentcc-gateway/.
#
# Upstream drops entries over time, and a model a customer still pins would
# then be priced at nothing. So every entry upstream no longer has is kept as
# it was; every other entry takes upstream's value.
#
# models.dev fills the models litellm does not list. Those entries carry
# "source": "models.dev", are derived again on each run, and lose to litellm.
# So do the models of OpenRouter's own list, under "openrouter/".
# The merge lives in scripts/merge_pricing.py, and what a vendor states and
# litellm has wrong in scripts/pricing_corrections.json.
set -euo pipefail

URL="https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
MODELS_DEV_URL="https://models.dev/api.json"
OPENROUTER_URL="https://openrouter.ai/api/v1/models"
DEST="internal/modeldb/litellm.json"
COLLECTOR="../fi-collector/pkg/pricing/model_prices.json"

upstream=$(mktemp)
models_dev=$(mktemp)
openrouter=$(mktemp)
trap 'rm -f "$upstream" "$models_dev" "$openrouter"' EXIT

echo "Downloading litellm pricing data..."
curl -sSfL "$URL" -o "$upstream"
echo "Downloading models.dev pricing data..."
curl -sSfL "$MODELS_DEV_URL" -o "$models_dev"
echo "Downloading OpenRouter's model list..."
curl -sSfL "$OPENROUTER_URL" -o "$openrouter"

python3 scripts/merge_pricing.py "$upstream" "$models_dev" "$openrouter" "$DEST" "$COLLECTOR"
echo "Saved to $DEST and $COLLECTOR"
