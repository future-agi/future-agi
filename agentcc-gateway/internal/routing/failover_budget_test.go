package routing

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func budgetRouter(t *testing.T) *Router {
	t.Helper()
	router, err := NewRouter(config.RoutingConfig{
		DefaultStrategy: "least-latency",
		Targets: map[string][]config.RoutingTargetConfig{"model": {
			{Provider: "a"}, {Provider: "b"}, {Provider: "c"}, {Provider: "d"},
		}},
	}, map[string]bool{"a": true, "b": true, "c": true, "d": true}, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(router.Close)
	// Deterministic order, independent of the round-robin counter.
	for i, id := range []string{"a", "b", "c", "d"} {
		router.RecordLatency(id, time.Duration(i+1)*time.Millisecond)
	}
	return router
}

func TestFailoverRefusalsDoNotSpendAttempts(t *testing.T) {
	cases := []struct {
		name        string
		budget      int
		refused     []string
		failed      []string
		calls       []string
		provider    string
		retry       bool
		unavailable bool
	}{
		{name: "healthy-third-budget-one", budget: 1, refused: []string{"a", "b"}, calls: []string{"c"}, provider: "c"},
		{name: "healthy-third-budget-two", budget: 2, refused: []string{"a", "b"}, calls: []string{"c"}, provider: "c"},
		{name: "healthy-third-retry", budget: 1, refused: []string{"a", "b"}, calls: []string{"c"}, provider: "c", retry: true},
		{name: "all-refused", budget: 2, refused: []string{"a", "b", "c", "d"}, unavailable: true},
		{name: "all-refused-retry", budget: 1, refused: []string{"a", "b", "c", "d"}, retry: true, unavailable: true},
		{name: "upstream-budget", budget: 2, refused: []string{"a"}, failed: []string{"b", "c"}, calls: []string{"b", "c"}},
		{name: "mixed-budget", budget: 2, refused: []string{"a", "c"}, failed: []string{"b"}, calls: []string{"b", "d"}, provider: "d"},
		{name: "last-real-error", budget: 2, refused: []string{"a", "c", "d"}, failed: []string{"b"}, calls: []string{"b"}},
	}
	for _, scope := range []string{"operator", "org"} {
		for _, tc := range cases {
			t.Run(scope+"/"+tc.name, func(t *testing.T) {
				router := budgetRouter(t)
				registry := NewCircuitBreakerRegistry(config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}, nil)
				var retryer *Retryer
				if tc.retry {
					retryer = NewRetryer(config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Nanosecond})
				}
				fo := NewFailover(config.FailoverConfig{Enabled: true, MaxAttempts: tc.budget}, router, retryer, registry)
				if scope == "org" {
					fo = fo.WithOrgCircuitBreakers("org-a", func(string) bool { return false })
				}
				refusedBreakers := map[string]*CircuitBreaker{}
				refusedAt := map[string]time.Time{}
				for _, id := range tc.refused {
					cb := fo.circuitBreakerFor(id)
					recordAdmittedFailure(t, cb, errors.New("synthetic failure"))
					refusedBreakers[id], refusedAt[id] = cb, cb.lastFailure
				}
				var calls, considered []string
				fo = fo.WithCircuitBreakerFilter(func(id string) bool {
					considered = append(considered, id)
					return scope == "operator"
				})
				upstreamErr := models.ErrUpstreamProvider(503, "synthetic upstream failure")
				result, err := fo.Execute(context.Background(), "model", func(_ context.Context, id, _ string) error {
					calls = append(calls, id)
					for _, failed := range tc.failed {
						if id == failed {
							return upstreamErr
						}
					}
					return nil
				})
				if !reflect.DeepEqual(calls, tc.calls) {
					t.Fatalf("breaker refusals consumed or retried the upstream budget: calls=%v want=%v result=%+v err=%v", calls, tc.calls, result, err)
				}
				for id, cb := range refusedBreakers {
					if cb.State() != StateOpen || cb.lastFailure != refusedAt[id] || cb.failures != 1 {
						t.Fatalf("refused target %s recorded an outcome", id)
					}
				}
				seen := map[string]bool{}
				for _, id := range considered {
					if seen[id] {
						t.Fatalf("target reconsidered: %v", considered)
					}
					seen[id] = true
				}
				switch {
				case tc.provider != "":
					if err != nil || result == nil || result.ProviderID != tc.provider {
						t.Fatalf("healthy target not returned: result=%+v err=%v", result, err)
					}
					if result.Attempts != len(tc.calls) || result.OriginalProvider != "a" || !result.FallbackUsed {
						t.Fatalf("incorrect admitted-attempt metadata: %+v", result)
					}
				case tc.unavailable:
					var apiErr *models.APIError
					if result != nil || !errors.As(err, &apiErr) || apiErr.Status != http.StatusServiceUnavailable || apiErr.Code != "all_providers_unavailable" || !strings.Contains(apiErr.Message, "unavailable") {
						t.Fatalf("all refused: result=%+v err=%v; want typed 503 unavailable", result, err)
					}
					if !reflect.DeepEqual(considered, []string{"a", "b", "c", "d"}) {
						t.Fatalf("each target must be considered once: %v", considered)
					}
				default:
					if result != nil || err != upstreamErr {
						t.Fatalf("last real provider error lost: result=%+v err=%v", result, err)
					}
				}
			})
		}
	}
}

func TestFailoverAdmissionExclusionProvenance(t *testing.T) {
	for _, scenario := range []string{"all-excluded", "open-and-excluded", "upstream-exclusion"} {
		t.Run(scenario, func(t *testing.T) {
			router := budgetRouter(t)
			registry := NewCircuitBreakerRegistry(config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}, nil)
			fo := NewFailover(config.FailoverConfig{Enabled: true, MaxAttempts: 1}, router, nil, registry)
			unavailable := models.ErrForbidden("synthetic model unavailable")
			upstream := ExcludeTarget(unavailable)
			var admitted, called []string
			if scenario == "open-and-excluded" {
				recordAdmittedFailure(t, registry.Get("b"), errors.New("synthetic failure"))
			}
			fo = fo.WithAdmission(func(_ context.Context, id string) (*ProbeLease, error) {
				admitted = append(admitted, id)
				if scenario == "upstream-exclusion" && id == "a" {
					lease, allowed := registry.Get(id).Acquire()
					if !allowed {
						t.Fatal("a was not admitted")
					}
					return lease, nil
				}
				if scenario == "open-and-excluded" && id == "b" {
					return nil, CircuitOpenError()
				}
				return nil, ExcludeTarget(unavailable)
			})
			result, err := fo.Execute(context.Background(), "model", func(_ context.Context, id, _ string) error {
				called = append(called, id)
				return upstream
			})
			switch scenario {
			case "all-excluded":
				if err != unavailable || result != nil || len(called) != 0 || !reflect.DeepEqual(admitted, []string{"a", "b", "c", "d"}) {
					t.Fatalf("all excluded: result=%+v err=%v admitted=%v called=%v", result, err, admitted, called)
				}
			case "open-and-excluded":
				var apiErr *models.APIError
				if result != nil || !errors.As(err, &apiErr) || apiErr.Code != "all_providers_unavailable" || len(called) != 0 {
					t.Fatalf("mixed refusals: result=%+v err=%v called=%v", result, err, called)
				}
			case "upstream-exclusion":
				if result != nil || err != upstream || !reflect.DeepEqual(called, []string{"a"}) || !reflect.DeepEqual(admitted, []string{"a"}) {
					t.Fatalf("upstream outcome became admission: result=%+v err=%v admitted=%v called=%v", result, err, admitted, called)
				}
			}
		})
	}
}

// A target the caller's credential does not grant is excluded with a dispatch
// rejection. That rejection is the answer only when every target was excluded
// for it. Mixed with another exclusion or a circuit refusal, in either order,
// or with a target that was never offered, the answer is ordinary
// unavailability, which stays retryable, and nothing is called.
func TestFailoverRejectionDoesNotMaskOtherExclusions(t *testing.T) {
	rejection := models.ErrForbidden("synthetic target not granted")
	other := models.ErrForbidden("synthetic other exclusion")
	all := func(reason string) map[string]string {
		return map[string]string{"a": reason, "b": reason, "c": reason, "d": reason}
	}
	with := func(id, reason string) map[string]string {
		reasons := all("reject")
		reasons[id] = reason
		return reasons
	}
	for _, tc := range []struct {
		name      string
		reasons   map[string]string // per provider: "reject", "other" or "open"
		unhealthy string
		rejected  bool
	}{
		{name: "all-rejected", reasons: all("reject"), rejected: true},
		{name: "other-then-rejected", reasons: with("a", "other")},
		{name: "rejected-then-other", reasons: with("d", "other")},
		{name: "open-then-rejected", reasons: with("a", "open")},
		{name: "rejected-then-open", reasons: with("d", "open")},
		{name: "rejected-and-one-never-offered", reasons: all("reject"), unhealthy: "d"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			router := budgetRouter(t)
			if tc.unhealthy != "" {
				router.SetHealthy(tc.unhealthy, false)
			}
			var admitted, called []string
			fo := NewFailover(config.FailoverConfig{Enabled: true, MaxAttempts: 1}, router, nil, nil).WithAdmission(func(_ context.Context, id string) (*ProbeLease, error) {
				admitted = append(admitted, id)
				switch tc.reasons[id] {
				case "open":
					return nil, CircuitOpenError()
				case "other":
					return nil, ExcludeTarget(other)
				}
				return nil, ExcludeTarget(RejectDispatch(rejection))
			})
			result, err := fo.Execute(context.Background(), "model", func(_ context.Context, id, _ string) error {
				called = append(called, id)
				return nil
			})
			if result != nil || len(called) != 0 {
				t.Fatalf("an excluded target was called: result=%+v called=%v", result, called)
			}
			wantAdmitted := []string{"a", "b", "c", "d"}
			if tc.unhealthy != "" {
				wantAdmitted = []string{"a", "b", "c"}
			}
			if !reflect.DeepEqual(admitted, wantAdmitted) {
				t.Fatalf("each offered target must be considered once: %v, want %v", admitted, wantAdmitted)
			}
			if tc.rejected {
				if DispatchRejection(err) != rejection {
					t.Fatalf("every target rejected: err=%v, want the rejection", err)
				}
				return
			}
			var apiErr *models.APIError
			if DispatchRejection(err) != nil || !errors.As(err, &apiErr) || apiErr.Status != http.StatusServiceUnavailable || apiErr.Code != "all_providers_unavailable" {
				t.Fatalf("mixed exclusions: err=%v, want typed 503 unavailable, not the rejection", err)
			}
		})
	}
}

// ExcludeTargets admits each of the model's targets once, in target order,
// whatever its health and whether or not it overrides the model, and returns
// the providers admit excluded. Excluding every target is not an error: the
// walk only computes the set. Any error that is not an exclusion ends the walk
// at once and is returned without a set. A provider listed by two targets is
// admitted once.
func TestExcludeTargetsOnlyComputesTheExcludedSet(t *testing.T) {
	refusal := models.ErrForbidden("synthetic target not granted")
	stop := errors.New("synthetic key gone")
	targets := []config.RoutingTargetConfig{{Provider: "keeps"}, {Provider: "overrides", ModelOverride: "model-prod"}, {Provider: "keeps", ModelOverride: "model-alt"}}
	for _, tc := range []struct {
		name         string
		unhealthy    []string
		answers      map[string]string // per provider: "exclude" or "stop"; admitted otherwise
		wantSet      map[string]bool
		wantErr      error
		wantAdmitted []string
	}{
		{name: "none-excluded", wantAdmitted: []string{"keeps", "overrides"}},
		{name: "one-excluded", answers: map[string]string{"keeps": "exclude"},
			wantSet: map[string]bool{"keeps": true}, wantAdmitted: []string{"keeps", "overrides"}},
		{name: "every-target-excluded-is-not-an-error", answers: map[string]string{"keeps": "exclude", "overrides": "exclude"},
			wantSet: map[string]bool{"keeps": true, "overrides": true}, wantAdmitted: []string{"keeps", "overrides"}},
		{name: "unhealthy-targets-are-admitted-too", unhealthy: []string{"keeps", "overrides"}, answers: map[string]string{"overrides": "exclude"},
			wantSet: map[string]bool{"overrides": true}, wantAdmitted: []string{"keeps", "overrides"}},
		{name: "stop-on-the-first-target", answers: map[string]string{"keeps": "stop", "overrides": "exclude"},
			wantErr: stop, wantAdmitted: []string{"keeps"}},
		{name: "stop-after-an-exclusion", answers: map[string]string{"keeps": "exclude", "overrides": "stop"},
			wantErr: stop, wantAdmitted: []string{"keeps", "overrides"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			router, err := NewRouter(config.RoutingConfig{
				DefaultStrategy: "round-robin",
				Targets:         map[string][]config.RoutingTargetConfig{"model": targets},
			}, map[string]bool{"keeps": true, "overrides": true}, nil)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(router.Close)
			for _, id := range tc.unhealthy {
				router.SetHealthy(id, false)
			}
			var admitted []string
			set, err := router.ExcludeTargets("model", func(id string) error {
				admitted = append(admitted, id)
				switch tc.answers[id] {
				case "exclude":
					return ExcludeTarget(refusal)
				case "stop":
					return stop
				}
				return nil
			})
			if err != tc.wantErr {
				t.Fatalf("err = %v, want %v", err, tc.wantErr)
			}
			if !reflect.DeepEqual(set, tc.wantSet) {
				t.Fatalf("excluded set = %v, want %v", set, tc.wantSet)
			}
			if !reflect.DeepEqual(admitted, tc.wantAdmitted) {
				t.Fatalf("admitted %v, want %v", admitted, tc.wantAdmitted)
			}
		})
	}
}

// PickableTargets lists the targets a selection with nothing excluded could
// pick, under the same rules as SelectForScope: with the exact-model rule on,
// only targets that keep the model's name, unless every target overrides it
// (an alias); only healthy targets, or unhealthy ones the independent
// predicate serves. It takes no strategy state: a round-robin selection made
// afterwards still starts at the first target.
func TestPickableTargetsMirrorsSelectionWithoutChangingIt(t *testing.T) {
	exact := []config.RoutingTargetConfig{{Provider: "keeps"}, {Provider: "overrides", ModelOverride: "model-prod"}}
	alias := []config.RoutingTargetConfig{{Provider: "keeps", ModelOverride: "model-a"}, {Provider: "overrides", ModelOverride: "model-b"}}
	for _, tc := range []struct {
		name         string
		targets      []config.RoutingTargetConfig
		requireExact bool
		unhealthy    []string
		independent  string
		want         []string
	}{
		{name: "exact/healthy", targets: exact, requireExact: true, want: []string{"keeps"}},
		{name: "exact/unhealthy", targets: exact, requireExact: true, unhealthy: []string{"keeps"}},
		{name: "exact/unhealthy-but-independently-served", targets: exact, requireExact: true, unhealthy: []string{"keeps"}, independent: "keeps", want: []string{"keeps"}},
		{name: "not-exact/healthy", targets: exact, want: []string{"keeps", "overrides"}},
		{name: "not-exact/one-unhealthy", targets: exact, unhealthy: []string{"keeps"}, want: []string{"overrides"}},
		{name: "alias/healthy", targets: alias, requireExact: true, want: []string{"keeps", "overrides"}},
		{name: "alias/all-unhealthy", targets: alias, requireExact: true, unhealthy: []string{"keeps", "overrides"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			router, err := NewRouter(config.RoutingConfig{
				DefaultStrategy: "round-robin",
				Targets:         map[string][]config.RoutingTargetConfig{"model": tc.targets},
			}, map[string]bool{"keeps": true, "overrides": true}, nil)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(router.Close)
			for _, id := range tc.unhealthy {
				router.SetHealthy(id, false)
			}
			var independent func(string) bool
			if tc.independent != "" {
				independent = func(id string) bool { return id == tc.independent }
			}
			for i := 0; i < 3; i++ {
				if got := router.PickableTargets("model", tc.requireExact, independent); !reflect.DeepEqual(got, tc.want) {
					t.Fatalf("pickable targets = %v, want %v", got, tc.want)
				}
			}
			if len(tc.want) < 2 {
				return
			}
			// Two healthy candidates: had PickableTargets advanced round-robin,
			// three calls would have left the next pick on the second target.
			first, err := router.SelectForScope("model", nil, tc.requireExact, independent)
			if err != nil || first.Target.ProviderID != tc.want[0] {
				t.Fatalf("first selection after PickableTargets: %+v, %v; want %s", first, err, tc.want[0])
			}
		})
	}
}

func TestFailoverSelectionExhaustedReturnsUnavailable(t *testing.T) {
	router := budgetRouter(t)
	for _, id := range []string{"a", "b", "c", "d"} {
		router.SetHealthy(id, false)
	}
	fo := NewFailover(config.FailoverConfig{Enabled: true, MaxAttempts: 2}, router, nil, nil)
	result, err := fo.Execute(context.Background(), "model", func(context.Context, string, string) error {
		t.Fatal("unavailable target was called")
		return nil
	})
	var apiErr *models.APIError
	if result != nil || !errors.As(err, &apiErr) || apiErr.Status != http.StatusServiceUnavailable || apiErr.Code != "all_providers_unavailable" {
		t.Fatalf("selection exhausted: result=%+v err=%v; want typed 503 unavailable", result, err)
	}
}

func TestFailoverCancellationDuringRefusalTraversal(t *testing.T) {
	for _, realErrorFirst := range []bool{false, true} {
		t.Run(fmt.Sprint(realErrorFirst), func(t *testing.T) {
			router := budgetRouter(t)
			registry := NewCircuitBreakerRegistry(config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}, nil)
			fo := NewFailover(config.FailoverConfig{Enabled: true, MaxAttempts: 3}, router, nil, registry)
			refused := "a"
			if realErrorFirst {
				refused = "b"
			}
			recordAdmittedFailure(t, registry.Get(refused), errors.New("synthetic failure"))
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var considered, calls []string
			fo = fo.WithCircuitBreakerFilter(func(id string) bool {
				considered = append(considered, id)
				if id == refused {
					cancel()
				}
				return true
			})
			upstreamErr := models.ErrUpstreamProvider(503, "synthetic upstream failure")
			result, err := fo.Execute(ctx, "model", func(_ context.Context, id, _ string) error {
				calls = append(calls, id)
				return upstreamErr
			})
			wantErr := error(context.Canceled)
			wantConsidered := []string{"a"}
			var wantCalls []string
			if realErrorFirst {
				wantErr = upstreamErr
				wantConsidered = []string{"a", "b"}
				wantCalls = []string{"a"}
			}
			if result != nil || err != wantErr || !reflect.DeepEqual(calls, wantCalls) || !reflect.DeepEqual(considered, wantConsidered) {
				t.Fatalf("cancellation did not stop traversal: result=%+v err=%v calls=%v considered=%v; want err=%v calls=%v considered=%v", result, err, calls, considered, wantErr, wantCalls, wantConsidered)
			}
		})
	}
}
