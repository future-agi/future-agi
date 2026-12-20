package routing

import (
	"errors"
	"reflect"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestHealthReadDoesNotCreateCircuitBreakers(t *testing.T) {
	reg := NewCircuitBreakerRegistry(config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}, nil)
	hm := NewHealthMonitor(nil, reg)
	for _, provider := range []string{"cold", "cold"} {
		health := hm.GetHealth(provider)
		if !health.Healthy || health.CircuitState != "closed" || len(reg.breakers) != 0 || len(reg.byProvider) != 0 || len(hm.stats) != 0 {
			t.Fatalf("cold health read mutated shared state: %+v", health)
		}
	}

	// No provider-level breaker exists, but all of its model circuits are open.
	model := reg.Get(BreakerKey("p", "one", ""))
	model.RecordFailure(0, errors.New("test failure"))
	for _, want := range []CircuitState{StateOpen, StateHalfOpen} {
		before := len(reg.breakers)
		health := hm.GetHealth("p")
		if health.CircuitState != want.String() || health.Healthy != (want != StateOpen) || len(reg.breakers) != before {
			t.Fatalf("non-creating health lost model aggregation: %+v, want %s", health, want)
		}
		reg.Get(BreakerKey("p", "two", ""))
	}
	// Reading through an existing provider breaker gives the same aggregation.
	before := hm.GetHealth("p")
	reg.Get("p")
	if after := hm.GetHealth("p"); !reflect.DeepEqual(before, after) {
		t.Fatalf("provider allocation changed health: before=%+v after=%+v", before, after)
	}
	reg.Get("p").RecordFailure(0, errors.New("provider failure"))
	if health := hm.GetHealth("p"); health.Healthy || health.CircuitState != "open" {
		t.Fatalf("provider's own open circuit was ignored: %+v", health)
	}
}
