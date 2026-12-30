package server

import (
	"context"
	"errors"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	probeLimitModel = "probe-limit-model"
	probeLimitBurst = 12
)

func probeLimitOrg(successes int) *tenant.OrgConfig {
	return &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"p": {Enabled: true, APIKey: "synthetic-org-key", Models: []string{probeLimitModel}},
		},
		Routing: &tenant.RoutingConfig{
			CircuitBreaker: &tenant.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, SuccessThreshold: successes, Cooldown: "10ms"},
		},
	}
}

func waitProbeLimitCooldown(t *testing.T, cb *routing.CircuitBreaker) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for cb.Refusing() {
		if time.Now().After(deadline) {
			t.Fatal("circuit still refuses calls after its cooldown")
		}
		time.Sleep(time.Millisecond)
	}
}

// acquireProbeBurst asks for probeLimitBurst admissions at once and returns
// the leases it got, all still held.
func acquireProbeBurst(cb *routing.CircuitBreaker) []*routing.ProbeLease {
	var wg sync.WaitGroup
	start := make(chan struct{})
	granted := make(chan *routing.ProbeLease, probeLimitBurst)
	for i := 0; i < probeLimitBurst; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			if lease, ok := cb.Acquire(); ok {
				granted <- lease
			}
		}()
	}
	close(start)
	wg.Wait()
	close(granted)
	var leases []*routing.ProbeLease
	for lease := range granted {
		leases = append(leases, lease)
	}
	return leases
}

// Both registries an org's circuit breaker config builds, for internal keys and
// for customer keys, admit one half-open probe at a time.
func TestOrgCircuitAdmitsOneHalfOpenProbe(t *testing.T) {
	for _, tc := range []struct {
		name  string
		build func(*tenant.OrgConfig) *routing.CircuitBreakerRegistry
	}{
		{"internal key", func(org *tenant.OrgConfig) *routing.CircuitBreakerRegistry {
			return orgBreakers(org.Routing, nil)
		}},
		{"customer key", func(org *tenant.OrgConfig) *routing.CircuitBreakerRegistry {
			return (&Handlers{}).buildOrgFailover("org-a", org, &InjectedDeps{}).failover.Breakers()
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			outage := models.ErrUpstreamProvider(http.StatusServiceUnavailable, "synthetic outage")
			cb := tc.build(probeLimitOrg(2)).Get(routing.BreakerKey("p", probeLimitModel, ""))
			lease, ok := cb.Acquire()
			if !ok {
				t.Fatal("closed circuit refused a call")
			}
			lease.Complete(ctx, outage)

			// A failed probe opens the circuit again, an abandoned one frees its
			// place, and two successes close it.
			for _, step := range []struct {
				name   string
				settle func(*routing.ProbeLease)
				want   routing.CircuitState
			}{
				{"failure", func(l *routing.ProbeLease) { l.Complete(ctx, outage) }, routing.StateOpen},
				{"abandoned", func(l *routing.ProbeLease) { l.Abandon() }, routing.StateHalfOpen},
				{"first success", func(l *routing.ProbeLease) { l.Complete(ctx, nil) }, routing.StateHalfOpen},
				{"second success", func(l *routing.ProbeLease) { l.Complete(ctx, nil) }, routing.StateClosed},
			} {
				waitProbeLimitCooldown(t, cb)
				leases := acquireProbeBurst(cb)
				if len(leases) != 1 {
					t.Fatalf("%s: half-open circuit admitted %d of %d concurrent calls, want 1", step.name, len(leases), probeLimitBurst)
				}
				if _, ok := cb.Acquire(); ok {
					t.Fatalf("%s: half-open circuit admitted a second call before its probe settled", step.name)
				}
				step.settle(leases[0])
				if got := cb.State(); got != step.want {
					t.Fatalf("%s: circuit is %v, want %v", step.name, got, step.want)
				}
			}
			if leases := acquireProbeBurst(cb); len(leases) != probeLimitBurst {
				t.Fatalf("recovered circuit admitted %d of %d concurrent calls, want all", len(leases), probeLimitBurst)
			}
		})
	}
}

// A burst after the cooldown sends one call to the org's provider; the rest are
// refused while that call runs.
func TestOrgFailoverSendsOneProbeOfARecoveryBurst(t *testing.T) {
	fo := (&Handlers{}).buildOrgFailover("org-a", probeLimitOrg(1), &InjectedDeps{}).failover
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	outage := models.ErrUpstreamProvider(http.StatusServiceUnavailable, "synthetic outage")
	if _, err := fo.Execute(ctx, probeLimitModel, func(context.Context, string, string) error { return outage }); err == nil {
		t.Fatal("the outage call succeeded")
	}
	cb := fo.Breakers().Get(routing.BreakerKey(orgTargetID("org-a", "p"), probeLimitModel, ""))
	if cb.State() == routing.StateClosed {
		t.Fatal("the outage did not open the org's circuit")
	}
	waitProbeLimitCooldown(t, cb)

	var calls atomic.Int32
	release := make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	results := make(chan error, probeLimitBurst)
	for i := 0; i < probeLimitBurst; i++ {
		go func() {
			_, err := fo.Execute(ctx, probeLimitModel, func(context.Context, string, string) error {
				calls.Add(1)
				<-release
				return nil
			})
			results <- err
		}()
	}
	for i := 0; i < probeLimitBurst-1; i++ {
		select {
		case err := <-results:
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || apiErr.Status != http.StatusServiceUnavailable {
				t.Fatalf("refused call returned %v, want a 503", err)
			}
		case <-time.After(3 * time.Second):
			t.Fatalf("%d calls reached the recovering provider at once, want 1", calls.Load())
		}
	}
	unblock()
	if err := <-results; err != nil {
		t.Fatalf("the probe failed: %v", err)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("%d calls reached the recovering provider, want 1", got)
	}
	if got := cb.State(); got != routing.StateClosed {
		t.Fatalf("circuit is %v after a successful probe, want closed", got)
	}
}
