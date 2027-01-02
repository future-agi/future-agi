package openai

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestPinManagedVercel(t *testing.T) {
	for _, tc := range []struct {
		name    string
		eff     models.EffectiveDataPolicy
		wantPin bool
	}{
		{"deny pins disallowPromptTraining", models.EffectiveDataPolicy{DataCollection: "deny"}, true},
		{"empty fails closed and pins disallowPromptTraining", models.EffectiveDataPolicy{}, true},
		{"zdr flag never writes zeroDataRetention", models.EffectiveDataPolicy{DataCollection: "deny", ZDR: true}, true},
		{"allow omits and clears providerOptions", models.EffectiveDataPolicy{DataCollection: "allow"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model: "openai/gpt-4o",
				Extra: map[string]json.RawMessage{
					"providerOptions": json.RawMessage(`{"gateway":{"order":["stale"]}}`),
					"seed":            json.RawMessage(`42`),
				},
			}
			got := PinManagedVercel(req, tc.eff)
			if !tc.wantPin {
				if got != nil {
					t.Fatalf("got %s, want nil", got)
				}
				if HasVercelRouting(req) {
					t.Fatalf("providerOptions not cleared: %+v", req.Extra)
				}
				if string(req.Extra["seed"]) != "42" {
					t.Fatalf("unrelated extra field dropped: %+v", req.Extra)
				}
				return
			}
			const want = `{"gateway":{"disallowPromptTraining":true}}`
			if string(got) != want {
				t.Fatalf("PinManagedVercel = %s, want %s", got, want)
			}
			if string(req.Extra["providerOptions"]) != want {
				t.Fatalf("req.Extra[providerOptions] = %s, want %s", req.Extra["providerOptions"], want)
			}
			if strings.Contains(string(got), "zeroDataRetention") {
				t.Fatalf("PinManagedVercel must never emit zeroDataRetention: %s", got)
			}
			if !HasVercelRouting(req) {
				t.Fatal("HasVercelRouting = false, want true")
			}
			// Mutating the returned slice must not affect subsequent pins.
			got[0] = 'X'
			next := PinManagedVercel(&models.ChatCompletionRequest{}, tc.eff)
			if string(next) != want {
				t.Fatalf("mutated package template: %s", next)
			}
		})
	}
}

func TestClearVercelRouting(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Extra: map[string]json.RawMessage{
			"providerOptions": json.RawMessage(`{"gateway":{"disallowPromptTraining":true}}`),
			"temperature":     json.RawMessage(`0.2`),
		},
	}
	ClearVercelRouting(req)
	if HasVercelRouting(req) {
		t.Fatalf("providerOptions remained after ClearVercelRouting: %+v", req.Extra)
	}
	if string(req.Extra["temperature"]) != "0.2" {
		t.Fatalf("unrelated extra field removed: %+v", req.Extra)
	}

	plain := &models.ChatCompletionRequest{Model: "gpt-4o"}
	allocs := testing.AllocsPerRun(100, func() {
		ClearVercelRouting(plain)
		_ = HasVercelRouting(plain)
	})
	if allocs != 0 {
		t.Fatalf("ClearVercelRouting/HasVercelRouting on plain request allocated %v times, want 0", allocs)
	}
}

func TestClearManagedNoTrainingPinOnlyClearsExactServerPin(t *testing.T) {
	req := &models.ChatCompletionRequest{Model: "openai/gpt-4o"}
	PinManagedVercel(req, models.EffectiveDataPolicy{DataCollection: "deny"})
	ClearManagedNoTrainingPin(req)
	if HasVercelRouting(req) {
		t.Fatalf("ClearManagedNoTrainingPin left exact pin: %+v", req.Extra)
	}

	arbitrary := &models.ChatCompletionRequest{
		Model: "openai/gpt-4o",
		Extra: map[string]json.RawMessage{
			"providerOptions": json.RawMessage(`{"gateway":{"disallowPromptTraining":true,"caching":"auto"}}`),
		},
	}
	ClearManagedNoTrainingPin(arbitrary)
	if !HasVercelRouting(arbitrary) {
		t.Fatal("ClearManagedNoTrainingPin cleared non-exact providerOptions")
	}
}
