package ratelimit

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// gateway-v2 (fi-sec R3): a routing override (routing.targets[OLD] with
// model_override NEW, or a conditional route) sends a request for OLD to NEW
// (rc.RoutedModel, set before the pipeline runs). per_model_rpm counts such a
// request under both names, as the per-model budget judges both: NEW's RPM
// cannot be bypassed through OLD, and OLD's keeps counting. Both counters
// must have room or the request is refused, and a refused request counts
// under neither. The refusal is the one a direct request gets and does not
// name the routed target.

const (
	ome1057Org = "org-ome1057"
	ome1057Old = "old-model"
	ome1057New = "new-model"
)

// ome1057RC is a request for model, sent to routed by a routing override
// ("" or model: none), with the org's per_model_rpm stamped as the handler
// stamps it: one entry, for the requested model.
func ome1057RC(key, model, routed string, rpm string) *models.RequestContext {
	rc := r7RC(ome1057Org, key, model)
	rc.RoutedModel = routed
	rc.Metadata["org_rate_limit_per_model_rpm"] = `{"` + model + `":` + rpm + `}`
	return rc
}

func ome1057Refused(t *testing.T, what string, rc *models.RequestContext, p *Plugin) {
	t.Helper()
	res := p.ProcessRequest(context.Background(), rc)
	r7Refused(t, what, res, "per_model_rpm")
	if res.Error != nil && (strings.Contains(res.Error.Message, ome1057New) || strings.Contains(res.Error.Message, ome1057Old)) {
		t.Errorf("%s: refusal %q names a model, want the direct refusal's message", what, res.Error.Message)
	}
}

func TestOME1057PerModelRPMAliasCountsRoutedModel(t *testing.T) {
	ctx := context.Background()

	t.Run("new_direct_then_old_alias_refused", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "NEW direct", p.ProcessRequest(ctx, ome1057RC("k1", ome1057New, "", "1")))
		ome1057Refused(t, "OLD->NEW after NEW", ome1057RC("k2", ome1057Old, ome1057New, "1"), p)
		// The refused alias request counted under neither name: OLD
		// itself still has room for a request that is not routed to NEW.
		r7Allowed(t, "OLD unrouted after the refusal", p.ProcessRequest(ctx, ome1057RC("k2", ome1057Old, "", "1")))
	})

	t.Run("old_alias_then_new_direct_refused", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "OLD->NEW", p.ProcessRequest(ctx, ome1057RC("k1", ome1057Old, ome1057New, "1")))
		ome1057Refused(t, "NEW direct after OLD->NEW", ome1057RC("k2", ome1057New, "", "1"), p)
	})

	t.Run("old_alias_then_old_alias_refused", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "OLD->NEW #1", p.ProcessRequest(ctx, ome1057RC("k1", ome1057Old, ome1057New, "1")))
		ome1057Refused(t, "OLD->NEW #2", ome1057RC("k2", ome1057Old, ome1057New, "1"), p)
	})

	t.Run("old_alias_keeps_counting_old", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "OLD->NEW", p.ProcessRequest(ctx, ome1057RC("k1", ome1057Old, ome1057New, "1")))
		ome1057Refused(t, "OLD unrouted after OLD->NEW", ome1057RC("k2", ome1057Old, "", "1"), p)
	})

	// A limit above 1: the alias and direct requests share NEW's counter.
	t.Run("shared_counter_rpm_3", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "NEW direct #1", p.ProcessRequest(ctx, ome1057RC("k1", ome1057New, "", "3")))
		r7Allowed(t, "OLD->NEW #1", p.ProcessRequest(ctx, ome1057RC("k1", ome1057Old, ome1057New, "3")))
		r7Allowed(t, "OLD->NEW #2", p.ProcessRequest(ctx, ome1057RC("k2", ome1057Old, ome1057New, "3")))
		ome1057Refused(t, "NEW direct #2", ome1057RC("k2", ome1057New, "", "3"), p)
		ome1057Refused(t, "OLD->NEW #3", ome1057RC("k2", ome1057Old, ome1057New, "3"), p)
	})
}

// Pins: direct requests and unrelated models are unchanged.
func TestOME1057PerModelRPMDirectAndUnrelatedUnchanged(t *testing.T) {
	ctx := context.Background()

	t.Run("unrelated_models_own_counters", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "m-a", p.ProcessRequest(ctx, ome1057RC("k1", "m-a", "", "1")))
		r7Allowed(t, "m-b", p.ProcessRequest(ctx, ome1057RC("k1", "m-b", "", "1")))
		ome1057Refused(t, "m-a #2", ome1057RC("k2", "m-a", "", "1"), p)
		ome1057Refused(t, "m-b #2", ome1057RC("k2", "m-b", "", "1"), p)
	})

	t.Run("alias_leaves_unrelated_model_alone", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "OLD->NEW", p.ProcessRequest(ctx, ome1057RC("k1", ome1057Old, ome1057New, "1")))
		r7Allowed(t, "m-a", p.ProcessRequest(ctx, ome1057RC("k1", "m-a", "", "1")))
	})

	t.Run("direct_rpm_2", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "NEW #1", p.ProcessRequest(ctx, ome1057RC("k1", ome1057New, "", "2")))
		r7Allowed(t, "NEW #2", p.ProcessRequest(ctx, ome1057RC("k2", ome1057New, "", "2")))
		ome1057Refused(t, "NEW #3", ome1057RC("k1", ome1057New, "", "2"), p)
	})

	// An override to the model it names renames nothing: counted once.
	t.Run("routed_same_name_counted_once", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "NEW->NEW #1", p.ProcessRequest(ctx, ome1057RC("k1", ome1057New, ome1057New, "2")))
		r7Allowed(t, "NEW->NEW #2", p.ProcessRequest(ctx, ome1057RC("k2", ome1057New, ome1057New, "2")))
		ome1057Refused(t, "NEW->NEW #3", ome1057RC("k1", ome1057New, ome1057New, "2"), p)
	})

	// Another org's counters are its own.
	t.Run("other_org", func(t *testing.T) {
		p := r7Plugin()
		r7Allowed(t, "org-a OLD->NEW", p.ProcessRequest(ctx, ome1057RC("k1", ome1057Old, ome1057New, "1")))
		rc := r7RC("org-other", "k9", ome1057New)
		rc.Metadata["org_rate_limit_per_model_rpm"] = `{"` + ome1057New + `":1}`
		r7Allowed(t, "org-other NEW", p.ProcessRequest(ctx, rc))
	})
}
