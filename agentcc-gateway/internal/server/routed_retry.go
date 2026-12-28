package server

import (
	"context"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// mergeConfigRetryOverrides folds the x-agentcc-config retry section (if any)
// into base (the parsed x-agentcc-* retry headers). Explicit headers win over
// section fields. When the org did not explicitly disable retries, a
// non-disabled retry section may enable bounded per-request retries even when
// the org has no retry policy configured.
func mergeConfigRetryOverrides(ctx context.Context, base routing.RetryOverrides, orgCfg *tenant.OrgConfig) routing.RetryOverrides {
	reqCfg := models.RequestConfigFromContext(ctx)
	if reqCfg == nil || reqCfg.Retry == nil {
		return base
	}
	orgExplicitlyDisabled := orgCfg != nil && orgCfg.Routing != nil && orgCfg.Routing.Retry != nil && !orgCfg.Routing.Retry.Enabled
	return routing.MergeRequestRetryConfig(base, reqCfg.Retry, !orgExplicitlyDisabled)
}

// Direct catalogue routes may not have a strategy-router target. They still
// honor the org's retry policy. Failover-owned calls already run a Retryer and
// never call this wrapper (no multiplied retry budgets or duplicate holds).
func (h *Handlers) retryRoutedCall(ctx context.Context, org *tenant.OrgConfig, messagesDefault bool, kind models.AttemptKind, previous error, call func(context.Context, models.AttemptKind, error) error) error {
	var retryer *routing.Retryer
	if org != nil && org.Routing != nil && org.Routing.Retry != nil {
		retryer = routing.NewRetryer(h.buildOrgRetryConfig(org.Routing.Retry))
	} else if messagesDefault {
		// Preserve Messages' existing one retry before the first output, unless the
		// org explicitly disables or configures it, or the request supplied its
		// own x-agentcc-config retry section. No bytes have been committed.
		if o, ok := routing.RetryOverridesFromContext(ctx); !ok || !o.AllowEnable {
			retryer = routing.NewRetryer(config.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: 250 * time.Millisecond, MaxDelay: 250 * time.Millisecond, OnStatusCodes: []int{502, 504}})
		}
	}
	tries := 0
	_, err := retryer.Execute(ctx, func() error {
		tryCtx := retryer.TryContext(ctx, tries)
		tries++
		err := call(tryCtx, kind, previous)
		previous, kind = err, models.AttemptRetry
		return err
	})
	return err
}

// retryLeasedCall is retryRoutedCall for one provider whose circuit lease
// covers all its tries; it completes the lease when they fail. A retry the
// gateway refused to send carries an error as its reason only: the circuit
// counts the failure of the try that was sent, and nothing when none was.
func (h *Handlers) retryLeasedCall(ctx context.Context, org *tenant.OrgConfig, messagesDefault bool, kind models.AttemptKind, previous error, lease *routing.ProbeLease, call func(context.Context, models.AttemptKind, error) error) error {
	var sent error
	err := h.retryRoutedCall(ctx, org, messagesDefault, kind, previous, func(ctx context.Context, kind models.AttemptKind, previous error) error {
		err := call(ctx, kind, previous)
		if err != nil && !routing.IsHopSkipped(err) {
			sent = err
		}
		return err
	})
	if err == nil {
		return nil
	}
	if sent == nil {
		sent = err
	}
	lease.Complete(ctx, sent)
	return err
}
