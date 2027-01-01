package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A job keeps its routing options only when it has some. A fallback policy is
// one of them, also when the request sets nothing else.
func TestAFallbackPolicyIsAJobRoutingOption(t *testing.T) {
	if !hasJobRoutingOptions(&models.RoutingOptions{FallbackPolicy: &models.RequestFallbackPolicy{Disabled: true}}) {
		t.Error("a job with only a fallback policy has no routing options")
	}
	if hasJobRoutingOptions(&models.RoutingOptions{}) {
		t.Error("a job without options has some")
	}
}
