package ratelimit

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// per_key_max_parallel: each real API key of an org holds at most that many
// requests in flight; the slot frees when the request's post-plugins run.
func parallelRC(org, key, model, limit string) *models.RequestContext {
	rc := r7RC(org, key, model)
	rc.Metadata["org_rate_limit_per_key_max_parallel"] = limit
	return rc
}

func TestPerKeyMaxParallelHoldsAndFreesSlot(t *testing.T) {
	p := r7Plugin()
	defer p.Stop()
	ctx := context.Background()

	rc1 := parallelRC("org1", "k1", "gpt-4o", "1")
	r7Allowed(t, "first request", p.ProcessRequest(ctx, rc1))

	rc2 := parallelRC("org1", "k1", "gpt-4o", "1")
	r7Refused(t, "second in-flight request of the same key", p.ProcessRequest(ctx, rc2), "per_key_max_parallel")

	// Another key of the org has its own slot while k1 is full.
	rcOther := parallelRC("org1", "k2", "gpt-4o", "1")
	r7Allowed(t, "another key", p.ProcessRequest(ctx, rcOther))

	p.ProcessResponse(ctx, rc1)
	rc3 := parallelRC("org1", "k1", "gpt-4o", "1")
	r7Allowed(t, "request after the slot was released", p.ProcessRequest(ctx, rc3))
}

// A request another limit refuses must not keep a slot.
func TestPerKeyMaxParallelRefusedRequestKeepsNoSlot(t *testing.T) {
	p := r7Plugin()
	defer p.Stop()
	ctx := context.Background()

	mk := func() *models.RequestContext {
		rc := parallelRC("org1", "k1", "gpt-4o", "1")
		rc.Metadata["org_rate_limit_rpm"] = "1"
		return rc
	}
	rc1 := mk()
	r7Allowed(t, "first request", p.ProcessRequest(ctx, rc1))
	p.ProcessResponse(ctx, rc1)

	// The org RPM of 1 is spent: refused by it, not by the slot.
	rc2 := mk()
	r7Refused(t, "org rpm spent", p.ProcessRequest(ctx, rc2), "global_rpm")

	// With the RPM limit gone, the slot must be free.
	rc3 := parallelRC("org1", "k1", "gpt-4o", "1")
	r7Allowed(t, "slot of the refused request", p.ProcessRequest(ctx, rc3))
}

// A limit the caller sent in its own metadata is no limit.
func TestPerKeyMaxParallelIgnoresCallerMetadata(t *testing.T) {
	p := r7Plugin()
	defer p.Stop()
	ctx := context.Background()
	for i := 0; i < 3; i++ {
		rc := parallelRC("org1", "k1", "gpt-4o", "1")
		rc.CustomMetadataKeys = []string{"org_rate_limit_per_key_max_parallel"}
		r7Allowed(t, "caller-supplied limit", p.ProcessRequest(ctx, rc))
	}
}
