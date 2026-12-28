package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// givePolicy puts the test's key under a policy with check, in mode.
func (g *postBlockGateway) givePolicy(t *testing.T, mode, check string) {
	t.Helper()
	tenants := g.srv.handlers.tenantStore
	tenants.Set(postBlockOrg, &tenant.OrgConfig{Providers: tenants.Get(postBlockOrg).Providers, Guardrails: &tenant.GuardrailConfig{
		KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: mode, KeyIDs: []string{"cfg_1"},
			Checks: map[string]*tenant.GuardrailCheck{check: {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}}},
	}})
	if err := g.srv.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin).ReloadOrg(postBlockOrg); err != nil {
		t.Error(err)
	}
}

// A key gets a policy while its call is at the provider. That call keeps the
// configuration it began with, and the next one is checked.
func TestAKeyGetsAPolicyWhileItsCallRuns(t *testing.T) {
	const words = "keyword-blocklist"
	for _, tc := range []struct {
		path, check, bad, good string
	}{
		{"/v1/chat/completions", leakageCheck, `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, `{"model":"gpt-4o","messages":[{"role":"user","content":"harmless"}]}`},
		{"/v1/responses", leakageCheck, `{"model":"gpt-4o","input":"hi"}`, `{"model":"gpt-4o","input":"harmless"}`},
		{"/v1/embeddings", words, `{"model":"` + rf17Embedding + `","input":"zzforbidden"}`, `{"model":"` + rf17Embedding + `","input":"harmless"}`},
	} {
		t.Run(tc.path, func(t *testing.T) {
			var g *postBlockGateway
			var once sync.Once
			g = newPostBlockGateway(t, postBlockSetup{openaiModels: []string{rf17Embedding},
				checks: map[string]guardrails.Guardrail{words: blocklist.New(map[string]any{"words": []any{"zzforbidden"}})},
				upstream: func(w http.ResponseWriter, r *http.Request) {
					if r.Method == http.MethodPost { // not the list of models, which the gateway asks for at the start
						once.Do(func() { g.givePolicy(t, "enforce", tc.check) })
					}
					body, _ := io.ReadAll(r.Body)
					r.Body = io.NopCloser(strings.NewReader(string(body)))
					switch {
					case r.URL.Path == "/v1/embeddings":
						w.Header().Set("Content-Type", "application/json")
						_, _ = io.WriteString(w, `{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"model":"`+rf17Embedding+`","usage":{"prompt_tokens":3,"total_tokens":3}}`)
					case !strings.Contains(string(body), "harmless"): // the answer that the check blocks
					case r.URL.Path == "/v1/responses":
						w.Header().Set("Content-Type", "application/json")
						_, _ = io.WriteString(w, `{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o","output":`+bgCheckedMessage("hello")+`,"usage":{"input_tokens":5,"output_tokens":2,"total_tokens":7}}`)
					default:
						w.Header().Set("Content-Type", "application/json")
						_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}`)
					}
				}})
			if code, body := g.do(t, tc.path, tc.bad); code != http.StatusOK {
				t.Fatalf("the call that ran when the policy came: %d %s", code, body)
			}
			if code, body := g.do(t, tc.path, tc.bad); code != http.StatusForbidden || !strings.Contains(body, "content_blocked") {
				t.Errorf("the next call: %d %s, want the policy's 403", code, body)
			}
			if code, body := g.do(t, tc.path, tc.good); code != http.StatusOK {
				t.Errorf("a harmless call under the policy: %d %s", code, body)
			}
		})
	}
}

// A stored response is read under the key's policy of today, whatever the key had when it
// was made. That route gives no complete answer to a policy that blocks, so one refuses it.
func TestAStoredResponseIsReadUnderTheKeysPolicy(t *testing.T) {
	for mode, want := range map[string]int{"enforce": http.StatusForbidden, "monitor": http.StatusOK} {
		t.Run(mode, func(t *testing.T) {
			g := newPostBlockGateway(t, postBlockSetup{upstream: bgCheckedUpstream(bgCheckedCompleted(bgCheckedMessage(postBlockLeak)))})
			createBackground(t, g, "")
			g.givePolicy(t, mode, leakageCheck)
			code, body := g.get(t, "/v1/responses/"+bgCheckedID)
			if served := strings.Contains(body, "DROP "+"TABLE"); code != want || served != (want == http.StatusOK) {
				t.Errorf("got %d %s, want %d", code, body, want)
			}
		})
	}
}

// An answer from the cache of a time without a policy does not pass by the new policy.
func TestACachedAnswerIsNotServedPastANewPolicy(t *testing.T) {
	f := newCacheGateFixture(t, &tenant.GuardrailConfig{})
	for _, want := range []string{"", "hit_exact"} {
		w := f.send("selected", "restricted", "")
		if got := w.Header().Get("X-Agentcc-Cache"); w.Code != http.StatusOK || want != "" && got != want {
			t.Fatalf("without a policy: %d, cache %q, want %q", w.Code, got, want)
		}
	}
	f.setOrg(&tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}, Guardrails: cacheGateSettings(map[string]any{"expression": "request.user == 'restricted'"})})
	if w := f.send("selected", "restricted", ""); w.Code != http.StatusForbidden {
		t.Errorf("under the policy: %d %s", w.Code, w.Body.String())
	}
	if w := f.send("selected", "allowed", ""); w.Code != http.StatusOK {
		t.Errorf("another user under the policy: %d %s", w.Code, w.Body.String())
	}
}

type noKeyPolicies struct{}

func (noKeyPolicies) HasNoKeyPolicy(string, string) bool { return true }

// No receipt is made for the answer to a key without a policy. An answer without one
// does not go out when something asks for the check after all.
func TestAnAnswerWithoutAReceiptIsHeldWhenItsCheckBecomesRequired(t *testing.T) {
	for name, held := range map[string]any{"no policy": noKeyPolicies{}, "not certain": nil} {
		t.Run(name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Inspection = models.NewInspectionState(models.InspectionContract{Operation: "chat.completions", Input: models.InspectionSupported, Output: models.InspectionSupported})
			rc.Inspection.BindPrincipal("org", "key")
			rc.GuardrailSnapshot = held
			rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"hello"`)}}}}
			completeOutputInspection(rc)
			if made := rc.Inspection.IsComplete(models.InspectionOutput, rc.Response); made != (held == nil) {
				t.Fatalf("a receipt: %v, want %v", made, held == nil)
			}
			if err := rc.Inspection.ReleaseError(); err != nil {
				t.Fatalf("held although nothing asks for the check: %v", err)
			}
			rc.Inspection.Require(models.InspectionOutput)
			rc.Inspection.Decide(models.InspectionOutput, rc.Response)
			dst := httptest.NewRecorder()
			guard, w := newInspectionWriter(dst, rc.Inspection)
			_, _ = io.WriteString(w, "hello")
			guard.finish()
			if sent := dst.Body.String() == "hello"; sent != (held == nil) {
				t.Errorf("went out: %v, want %v (%d %s)", sent, held == nil, dst.Code, dst.Body.String())
			}
		})
	}
}

// The receipt of a first answer does not stand for a second one that got none.
func TestTheReceiptOfAnEarlierAnswerDoesNotReleaseALaterOne(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Inspection = models.NewInspectionState(models.InspectionContract{Operation: "chat.completions", Input: models.InspectionSupported, Output: models.InspectionSupported})
	rc.Inspection.BindPrincipal("org", "key")
	answer := func(text string) {
		rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(text)}}}}
		completeOutputInspection(rc)
	}
	answer(`"first"`)
	rc.GuardrailSnapshot = noKeyPolicies{}
	answer(`"second"`)
	rc.Inspection.Require(models.InspectionOutput)
	rc.Inspection.Decide(models.InspectionOutput, rc.Response)
	if err := rc.Inspection.ReleaseError(); err == nil || err.Code != "output_guardrail_unsupported" {
		t.Errorf("the second answer would go out without a check: %v", err)
	}
}
