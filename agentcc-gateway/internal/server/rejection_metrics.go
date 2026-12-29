package server

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	promplugin "github.com/futureagi/agentcc-gateway/internal/plugins/prometheus"
)

// rejectReasonAccessGroup is the agentcc_rejected_requests_total reason of
// a model the key's access groups do not allow.
const rejectReasonAccessGroup = promplugin.RejectReasonAccessGroup

// rejectionObserver is a pipeline plugin that counts the requests a handler
// refuses before the pipeline runs (the prometheus plugin). Those requests
// never reach its ProcessResponse.
type rejectionObserver interface {
	ObserveRejection(rc *models.RequestContext, reason string, err *models.APIError)
}

// observeRejection tells the engine's prometheus plugin, when there is one,
// that the handler refused rc with err before the pipeline ran. A dry run of
// admission answers no caller and is not counted.
func (h *Handlers) observeRejection(rc *models.RequestContext, reason string, err *models.APIError) {
	if h == nil || h.engine == nil || err == nil || rc.Flags.AdmissionDryRun != nil {
		return
	}
	if observer, ok := h.engine.Plugin("prometheus").(rejectionObserver); ok {
		observer.ObserveRejection(rc, reason, err)
	}
}
