package routing

import (
	"errors"
	"fmt"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestIsGatewayToolRefusal(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{"invalid_tool_choice", models.ErrToolRefusal("invalid_tool_choice", "x"), true},
		{"unsupported_tool_policy", models.ErrToolRefusal("unsupported_tool_policy", "x"), true},
		{"invalid_tool_policy", models.ErrToolRefusal("invalid_tool_policy", "x"), true},
		{"unsupported_tool", models.ErrToolRefusal("unsupported_tool", "x"), true},
		{"wrapped", fmt.Errorf("wrap: %w", models.ErrToolRefusal("invalid_tool_choice", "x")), true},
		{"502 with a refusal code", &models.APIError{Status: http.StatusBadGateway, Code: "invalid_tool_choice"}, false},
		{"plain 400, same code, not built by the gateway", models.ErrBadRequest("invalid_tool_choice", "x"), false},
		{"plain 400, other code", models.ErrBadRequest("invalid_request", "x"), false},
		{"plain error", errors.New("boom"), false},
		{"nil", nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := IsGatewayToolRefusal(tc.err); got != tc.want {
				t.Errorf("IsGatewayToolRefusal = %v, want %v", got, tc.want)
			}
		})
	}
}

// With 400 configured as a failover and retry status, a plain 400 is eligible and a
// gateway tool refusal is not. Removing the guard from either method fails this.
func TestToolRefusalIsNeverFailedOverOrRetried(t *testing.T) {
	failover := NewFailover(config.FailoverConfig{Enabled: true, OnStatusCodes: []int{http.StatusBadRequest}}, nil, nil, nil)
	retryer := NewRetryer(config.RetryConfig{Enabled: true, OnStatusCodes: []int{http.StatusBadRequest}})

	plain := models.ErrBadRequest("invalid_request", "x")
	refusal := models.ErrToolRefusal("invalid_tool_choice", "x")

	if !failover.ShouldFailover(plain) {
		t.Error("ShouldFailover(plain 400) = false, want true when 400 is configured")
	}
	// An upstream error that carries a refusal code was not raised by the gateway.
	upstream := models.ErrBadRequest("invalid_tool_choice", "upstream says no")
	if !failover.ShouldFailover(upstream) || !NewRetryer(config.RetryConfig{Enabled: true, OnStatusCodes: []int{http.StatusBadRequest}}).ShouldRetry(upstream) {
		t.Error("an upstream 400 with a refusal code must stay eligible for failover and retry")
	}
	if failover.ShouldFailover(refusal) || failover.ShouldFailover(fmt.Errorf("wrap: %w", refusal)) {
		t.Error("ShouldFailover(tool refusal) = true, want false")
	}
	if !retryer.ShouldRetry(plain) {
		t.Error("ShouldRetry(plain 400) = false, want true when 400 is configured")
	}
	if retryer.ShouldRetry(refusal) || retryer.ShouldRetry(fmt.Errorf("wrap: %w", refusal)) {
		t.Error("ShouldRetry(tool refusal) = true, want false")
	}
}
