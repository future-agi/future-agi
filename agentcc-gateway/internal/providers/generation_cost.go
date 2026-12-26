package providers

import (
	"context"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// GenerationCost asks provider id once what a call that it served cost, in upstream
// micros. It uses the provider as it is configured now.
func (r *Registry) GenerationCost(ctx context.Context, id string, lookup models.CostLookup) (int64, error) {
	p, _ := r.GetProvider(id)
	asker, ok := p.(interface {
		GenerationCost(context.Context, models.CostLookup) (int64, error)
	})
	if !ok {
		return 0, fmt.Errorf("provider %q does not tell what a call cost", id)
	}
	return asker.GenerationCost(ctx, lookup)
}
