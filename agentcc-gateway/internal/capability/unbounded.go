package capability

import (
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DefaultMaxCallUSD bounds a managed call whose SKU has no max_usd_per_call.
const DefaultMaxCallUSD = 5.0

// CodeRequestUnbounded is the refusal for a managed call with no bound.
const CodeRequestUnbounded = "request_unbounded"

// refuseUnbounded refuses, before any hold or vendor call, a managed call
// whose worst case exceeds the ceiling and is not bounded by its SKU's own
// max_usd_per_call.
func (c *Core) refuseUnbounded(capability string, cands []candidate, req Request) *models.APIError {
	ceiling := c.opts.MaxCallUSD
	if ceiling <= 0 {
		ceiling = DefaultMaxCallUSD
	}
	limit := reserveMicros(usdToPico(ceiling), 0)
	for _, cand := range cands {
		if cand.managed() && cand.sku.MaxUSDPerCall <= 0 && c.worstCase(cand, req) > limit {
			return &models.APIError{Status: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest, Code: CodeRequestUnbounded,
				Message:  fmt.Sprintf("This '%s' request is not bounded: ask for fewer units, or use your own vendor key.", capability),
				Metadata: map[string]any{"capability": capability, "max_usd_per_call": ceiling}}
		}
	}
	return nil
}
