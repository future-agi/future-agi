package server

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// routeRefused records a request the gateway refused while choosing its
// provider: resolving its route (a provider lock, the model, the key's access
// groups), the key's provider list, or the checks on the chosen route before
// any provider is called (chat's routed-request check and cost-cap
// qualification, every other endpoint's call cap gate). These refusals are
// answered before the pipeline runs, so neither its auth plugin nor its
// logging plugin has seen the request.
//
// The key is checked first, by the pipeline's own first plugins (the IP ACL,
// then auth). A request they refuse gets their refusal, returned here for
// the caller to answer with instead of err. Whether it also gets a
// request-log row depends on how far the key got:
//
//   - The key did not authenticate (no key, an unknown, revoked, expired or
//     inactive key, the IP ACL, a key store that cannot answer): no row, so
//     the gateway never writes a row to an organization's log for a request
//     it has not authenticated.
//   - The key authenticated and auth refused it on the key's own policy (a
//     model outside its allowed_models, its allowed_ips, its provider list):
//     one row for that refusal, with the key's id and org, as the pipeline
//     logs the same refusal (RequestFlags.KeyAuthenticated). Without it,
//     the org never sees the 403 and its error alerts never fire (TH-15424).
//
// A request that passes gets one row for err. Either row is written by the
// logging plugin as for a refusal inside the pipeline: the answer's status
// and error code, error_source "gateway", and no request or response body
// (RequestFlags.RouteRefused). A refusal that gets a row is also counted by
// the prometheus plugin (agentcc_requests_total with status "error",
// agentcc_errors_total) and in the alert rules, as a refusal inside the
// pipeline is. When auth passed, routeRefused returns nil and the caller
// answers with err as before.
func (h *Handlers) routeRefused(ctx context.Context, rc *models.RequestContext, err error) *models.APIError {
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	if apiErr := h.engine.RunRequestPlugins(ctx, rc, "ipacl", "auth"); apiErr != nil {
		// RunRequestPlugins recorded apiErr on rc: the row, if any, is for
		// the answer the caller gets.
		if rc.Flags.KeyAuthenticated {
			h.recordRouteRefusal(ctx, rc)
		}
		return apiErr
	}
	rc.AddError(err)
	h.recordRouteRefusal(ctx, rc)
	return nil
}

// recordRouteRefusal writes the request-log row of a route-stage refusal
// already recorded on rc and counts it in the request metrics.
func (h *Handlers) recordRouteRefusal(ctx context.Context, rc *models.RequestContext) {
	rc.Flags.RouteRefused = true
	// One call per plugin: RunResponsePlugins stops after the first plugin
	// once the request holds an error and no answer (WithheldAnswerError),
	// which a refusal always does.
	for _, name := range []string{"logging", "alerting", "prometheus"} {
		h.engine.RunResponsePlugins(ctx, rc, name)
	}
}

// routeRefusal is routeRefused for a caller that writes either answer the
// same way: the error to answer with.
func (h *Handlers) routeRefusal(ctx context.Context, rc *models.RequestContext, err error) error {
	if apiErr := h.routeRefused(ctx, rc, err); apiErr != nil {
		return apiErr
	}
	return err
}
