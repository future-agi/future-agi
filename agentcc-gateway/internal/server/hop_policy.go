package server

import (
	"context"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// OME-1057: every hop a request moves to after its first target (a gateway
// or org failover pick, its first attempt included when it is not the target
// routing judged; a model fallback hop from the request's models[], the
// org's or the node's chain, at resolution or after an error) is held to the
// same model-scoped checks as the first target: the key's access groups and
// allowed_models (routedModelACLFor), and every pipeline.HopPolicy plugin
// (RBAC's role, team and provider checks, the per-model budgets) on the
// hop's names. A refused hop is skipped, never dispatched; its spend, when
// it serves, is booked under the model it is judged as (noteHopModel).

// hopNames are the names a hop is judged on: name, the model the hop names
// (a fallback chain entry, or a failover target's model_override), and
// routed, the routing override it resolved to, when one renamed it. A name
// equal to the requested model, or to the model routing judged, was judged
// already and is not repeated; when nothing is left the requested model
// stands in, so the plugins still judge the hop's provider.
func hopNames(rc *models.RequestContext, names ...string) []string {
	out := make([]string, 0, len(names))
	for _, n := range names {
		if n == "" || n == rc.Model || (n == rc.RoutedModel && rc.RoutedSent == "") {
			continue
		}
		dup := false
		for _, o := range out {
			dup = dup || o == n
		}
		if !dup {
			out = append(out, n)
		}
	}
	if len(out) == 0 {
		out = append(out, rc.Model)
	}
	return out
}

// hopPolicyRefusal judges a hop to providerID on names (hopNames): the key's
// access groups and allowed_models, then every HopPolicy plugin. It returns
// the refusal, which names the requested model, or nil.
func (h *Handlers) hopPolicyRefusal(rc *models.RequestContext, providerID string, names ...string) *models.APIError {
	if providerID != "" {
		if !h.keyProviderAllowed(rc, providerID) {
			return models.ErrForbidden(fmt.Sprintf("API key does not have access to provider: %s", providerID))
		}
		if rc.RefusedFallbackProvider != "" && providerID == rc.RefusedFallbackProvider {
			return models.ErrForbidden(fmt.Sprintf("provider %q was refused earlier in this request", providerID))
		}
		if err := h.engine.AdmitProvider(context.Background(), rc, providerID); err != nil {
			if rc.RefusedFallbackProvider == "" {
				rc.RefusedFallbackProvider = providerID
			}
			return err
		}
	}
	judged := hopNames(rc, names...)
	for _, n := range judged {
		if err := h.routedModelACLFor(rc, n); err != nil {
			return err
		}
	}
	return h.engine.CheckHop(context.Background(), rc, providerID, judged...)
}

// hopRouted is the model a hop to providerID is booked under and recorded
// as routed to: the routing override it resolved to, else the model it
// names; "" when that is the requested model, bare or with providerID's
// prefix (noteRoutedModel's rule).
func hopRouted(rc *models.RequestContext, providerID, name, override string) string {
	routed := name
	if override != "" {
		routed = override
	}
	if routed == "" || routed == rc.Model || providerID+"/"+routed == rc.Model || routed == providerID+"/"+rc.Model {
		return ""
	}
	return routed
}

// noteHopModel records on rc the model the hop about to send sent is judged
// and booked under (routed, from hopRouted): policy plugins that judge the
// answer, the request log's resolved model and per-model spend follow the
// hop, not the target it moved from. followServedModel keeps routed while
// sent is the model the request sends.
func noteHopModel(rc *models.RequestContext, routed, sent string) {
	rc.RoutedModel = routed
	rc.RoutedSent = ""
	if routed != "" {
		rc.RoutedSent = sent
	}
}

// keyIdentityMetadata are the entries the auth plugin writes from the key
// that the hop checks read: RBAC's role, team and owner, the budgets' key
// name, owner and team, and the key's billing.
var keyIdentityMetadata = []string{"auth_key_name", "auth_key_owner", "key_role", "key_team", models.MetadataKeyBilling}

// withKeyIdentity runs fn with rc carrying the identity of the request's key
// as the auth plugin will write it (writeKeyAuthority): resolution-time
// fallback chooses a hop before the pipeline runs, and judges it as the
// pipeline will judge the request. An entry the key has no value for is
// absent while fn runs, whatever the request carried; every entry is put
// back as it was afterwards. A request with no key (keyless, licence
// authorized) is judged with none, as the pipeline judges it.
func (h *Handlers) withKeyIdentity(rc *models.RequestContext, fn func()) {
	want := map[string]string{}
	if key := h.lookupRequestKey(rc); key != nil {
		want["auth_key_id"], want["auth_key_name"], want["auth_key_owner"] = key.ID, key.Name, key.Owner
		for _, name := range []string{"role", "team"} {
			if v, ok := key.Metadata[name]; ok {
				want["key_"+name] = v
			}
		}
		// The key's platform-set billing, as writeKeyAuthority writes it: a
		// platform-funded key's hops are not held to the org's budgets.
		if key.Metadata["billing"] == models.BillingPlatformFunded {
			want[models.MetadataKeyBilling] = models.BillingPlatformFunded
		}
	}
	type saved struct {
		value   string
		present bool
	}
	before := make(map[string]saved, len(keyIdentityMetadata))
	for _, k := range keyIdentityMetadata {
		v, ok := rc.Metadata[k]
		before[k] = saved{v, ok}
		if w, set := want[k]; set {
			rc.Metadata[k] = w
		} else {
			delete(rc.Metadata, k)
		}
	}
	defer func() {
		for k, s := range before {
			restoreMetadata(rc, k, s.value, s.present)
		}
	}()
	fn()
}
