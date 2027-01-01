package server

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// managedEndpoint reports whether managed models serve rc's endpoint: chat
// completions, the Anthropic Messages API (/v1/messages), which reaches a
// managed provider only through the canonical chat path, and structured
// decisions (/v1/systemone), where resolveDecision restricts managed routing
// to native Jev models on a managed Vercel or TypeSafe provider. The other
// endpoints neither rewrite the upstream model ID nor bill an upstream-reported
// cost, so a managed request there would be mis-routed or mis-billed;
// /v1/messages/count_tokens ("anthropic_count_tokens") stays with the
// org's own providers.
func managedEndpoint(rc *models.RequestContext) bool {
	switch rc.EndpointType {
	case "", "chat", "anthropic_messages", "decision":
		return true
	}
	return false
}
