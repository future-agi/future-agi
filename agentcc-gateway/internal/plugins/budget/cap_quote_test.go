package budget

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCapPriceQualificationMatrix(t *testing.T) {
	for _, tc := range []struct {
		name    string
		card    models.PriceCard
		allowed bool
	}{
		{"explicit-free", models.PriceCard{Source: models.PriceSourceCatalog, ExplicitFree: true}, true},
		{"unknown-zero", models.PriceCard{Source: models.PriceSourceCatalog}, false},
		{"unknown-source", models.PriceCard{Request: 0.001}, false},
		{"media-dimension", models.PriceCard{Source: models.PriceSourceCatalog, Request: 0.001, Image: 0.01}, false},
		{"search-dimension", models.PriceCard{Source: models.PriceSourceCatalog, Request: 0.001, WebSearch: 0.01}, false},
		{"unbounded-reasoning", models.PriceCard{Source: models.PriceSourceCatalog, Request: 0.001, Reasoning: 0.01}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := capMoneyRequest(t, "org", "key-a", false)
			rc.Billing.EndpointSet = []models.EndpointRef{{Price: tc.card}}
			e := QualifyCapChat(rc, nil, 500, 256)
			if (e == nil) != tc.allowed {
				t.Fatalf("qualification=%v allowed=%v", e, tc.allowed)
			}
			if tc.allowed && RequestAdmission(rc).quoteMicros != 0 {
				t.Fatal("free card reserved positive spend")
			}
		})
	}
}

func TestCapLatePriceAndPassThroughMutationsRefused(t *testing.T) {
	rc := capMoneyRequest(t, "org", "key-a", true)
	rc.Billing.EndpointSet[0].Price.Request = 0.5
	if e := RecheckCapChat(rc); e == nil {
		t.Fatal("mutated exact price accepted")
	}
	rc = capMoneyRequest(t, "org", "key-a", false)
	rc.Request.Extra = map[string]json.RawMessage{"provider": json.RawMessage(`{"order":["unquoted"]}`)}
	if e := RecheckForwardedCapChat(rc); e == nil {
		t.Fatal("BYOK forwarded pass-through accepted")
	}
}

// A request whose history calls a function has no quote a cap can hold, in
// tool_calls and in the legacy function_call.
func TestCapQuoteRefusesAFunctionCallInTheHistory(t *testing.T) {
	call := models.FunctionCall{Name: "lookup", Arguments: "{}"}
	for name, m := range map[string]models.Message{
		"tool_calls":    {Role: "assistant", Content: json.RawMessage(`"Looking"`), ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: call}}},
		"function_call": {Role: "assistant", Content: json.RawMessage(`"Looking"`), FunctionCall: &call},
	} {
		rc := capMoneyRequest(t, "org", "key-a", false)
		rc.Request.Messages = append(rc.Request.Messages, m)
		if e := QualifyCapChat(rc, nil, 500, 256); e == nil {
			t.Errorf("%s: the request was quoted", name)
		}
	}
}

func TestCapReadsTheStepsThePromptCanReach(t *testing.T) {
	good := models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceCatalog}
	stepped := func(step models.PriceStep) models.PriceCard {
		c := good
		c.Steps = &models.PriceSteps{List: []models.PriceStep{step}}
		return c
	}
	dear, unbounded := models.PriceCard{Prompt: 2e-6, Completion: 4e-6}, models.PriceCard{Prompt: 2e-6, Completion: 4e-6, Reasoning: 5e-6}
	unknown := good
	unknown.UnknownPrice = true
	ownKey := stepped(models.PriceStep{MinPromptTokens: 2000, Card: unbounded}) // between the tokens and the bytes of long
	credits := ownKey
	ownKey.OwnKey = true
	long := `"` + strings.Repeat("word ", 1000) + `"`
	for _, tc := range []struct {
		name, content string
		card          models.PriceCard
		allowed       bool
	}{
		{"unknown price", `"hi"`, unknown, false},
		{"good step", long, stepped(models.PriceStep{MinPromptTokens: 1000, Card: dear}), true},
		{"unbounded step", long, stepped(models.PriceStep{MinPromptTokens: 1000, Card: unbounded}), false},
		{"unbounded step out of reach", `"hi"`, stepped(models.PriceStep{MinPromptTokens: 1000, Card: unbounded}), true},
		{"unbounded step, credits count the bytes", long, credits, false},
		{"unbounded step, an own key counts the tokens", long, ownKey, true},
		{"unbounded step at night", `"hi"`, stepped(models.PriceStep{UTCStart: 100, UTCEnd: 500, Card: unbounded}), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := capMoneyRequest(t, "org", "key-a", false)
			rc.Request.Messages[0].Content = json.RawMessage(tc.content)
			rc.Billing.EndpointSet = []models.EndpointRef{{Price: tc.card}}
			if e := QualifyCapChat(rc, nil, 500, 256); (e == nil) != tc.allowed {
				t.Fatalf("qualification=%v allowed=%v", e, tc.allowed)
			}
			if tc.name == "good step" {
				quote := RequestAdmission(rc).quoteMicros
				rc.Billing.EndpointSet[0].Price = dear
				rc.Billing.EndpointSet[0].Price.Source = models.PriceSourceCatalog
				if e := QualifyCapChat(rc, nil, 500, 256); e != nil || RequestAdmission(rc).quoteMicros != quote {
					t.Errorf("quoted %d, want the step's %d (%v)", quote, RequestAdmission(rc).quoteMicros, e)
				}
			}
		})
	}
}

func TestCapForwardedManagedNoTrainingPinOnly(t *testing.T) {
	rc := capMoneyRequest(t, "org", "key-a", true)
	rc.Request.Extra = map[string]json.RawMessage{
		"providerOptions": json.RawMessage(`{"gateway":{"disallowPromptTraining":true}}`),
	}
	// Pre-rewrite check must still refuse caller/plugin-added providerOptions.
	if e := RecheckCapChat(rc); e == nil {
		t.Fatal("pre-rewrite RecheckCapChat accepted providerOptions")
	}
	// Post-rewrite check accepts ONLY the exact server-owned no-training pin.
	if e := RecheckForwardedCapChat(rc); e != nil {
		t.Fatalf("RecheckForwardedCapChat refused managed no-training pin: %v", e)
	}
	// Any other providerOptions payload (e.g. caching or ZDR) remains refused.
	for _, raw := range []string{
		`{"gateway":{"disallowPromptTraining":true,"caching":"auto"}}`,
		`{"gateway":{"zeroDataRetention":true}}`,
		`{"openai":{"store":true}}`,
	} {
		rc.Request.Extra = map[string]json.RawMessage{"providerOptions": json.RawMessage(raw)}
		if e := RecheckForwardedCapChat(rc); e == nil {
			t.Fatalf("RecheckForwardedCapChat accepted arbitrary providerOptions %s", raw)
		}
	}
	// BYOK never accepts providerOptions after quotation.
	byok := capMoneyRequest(t, "org", "key-a", false)
	byok.Request.Extra = map[string]json.RawMessage{
		"providerOptions": json.RawMessage(`{"gateway":{"disallowPromptTraining":true}}`),
	}
	if e := RecheckForwardedCapChat(byok); e == nil {
		t.Fatal("BYOK RecheckForwardedCapChat accepted providerOptions")
	}
}
