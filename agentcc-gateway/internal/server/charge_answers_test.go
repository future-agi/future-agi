package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// chargeRequest is a small request of an API.
func chargeRequest(api, model string, stream bool) (path, body string) {
	switch api {
	case "messages":
		return "/v1/messages", fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, model, stream)
	case "responses":
		return "/v1/responses", fmt.Sprintf(`{"model":%q,"stream":%v,"input":"hi"}`, model, stream)
	}
	return "/v1/chat/completions", fmt.Sprintf(`{"model":%q,"stream":%v,"messages":[{"role":"user","content":"hi"}]}`, model, stream)
}

// lastFrame is the metadata of the error in the last event of a stream.
func lastFrame(t *testing.T, body string) map[string]any {
	t.Helper()
	at := strings.LastIndex(body, "data: ")
	var event struct {
		Error struct {
			Message  string
			Metadata map[string]any
		}
	}
	if at < 0 || json.Unmarshal([]byte(strings.TrimSpace(body[at+len("data: "):])), &event) != nil || event.Error.Message == "" {
		t.Fatalf("the last event is no error: %s", body)
	}
	return event.Error.Metadata
}

const brokenOff = `{"error":{"message":"synthetic: overloaded","type":"server_error","code":"server_is_overloaded"}}`

func cutConnection(w http.ResponseWriter) {
	w.(http.Flusher).Flush()
	noAnswer(w, nil, "")
}

// noAnswer drops the connection of a call that was sent.
func noAnswer(w http.ResponseWriter, _ *http.Request, _ string) {
	if conn, _, err := w.(http.Hijacker).Hijack(); err == nil {
		conn.Close()
	}
}

// Every refusal says whether the call was charged, streamed or not: on credits as the
// ledger has it. A stream that breaks says so in its last event, once it is settled.
func TestACallOnCreditsSaysWhetherItWasCharged(t *testing.T) {
	const balance = 1_000_000
	send := func(t *testing.T, api string, stream bool, set func(*managedTestGateway)) (*httptest.ResponseRecorder, int64) {
		g := newManagedTestGateway(t, managedOptIn())
		g.grant(t, "org-m", balance)
		set(g)
		path, body := chargeRequest(api, limitCheapModel, stream)
		w := dxRequest(g.srv, http.MethodPost, path, body, map[string]string{"Authorization": "Bearer " + managedOrgKey, "Content-Type": "application/json", "anthropic-version": "2023-06-01"})
		return w, g.account(t, "org-m").SpentMicros
	}
	for _, api := range []string{"chat", "messages"} {
		bothShapes(t, func(t *testing.T, stream bool) {
			for _, status := range []int{400, 429, 500, 529} {
				t.Run(fmt.Sprintf("%s/%d", api, status), func(t *testing.T) {
					w, spent := send(t, api, stream, func(g *managedTestGateway) { g.managed.status.Store(int32(status)) })
					h := w.Header()
					if w.Code < 400 || h.Get("x-agentcc-charge-known") != "true" || h.Get("x-agentcc-charge-billable") != "false" || h.Get("x-agentcc-charge") != "0.000000" || spent != 0 {
						t.Errorf("HTTP %d says known %q, billable %q, charge %q; the ledger has %d", w.Code, h.Get("x-agentcc-charge-known"), h.Get("x-agentcc-charge-billable"), h.Get("x-agentcc-charge"), spent)
					}
				})
			}
			// A call that was sent and got no answer is charged at its hold.
			t.Run(api+"/no answer", func(t *testing.T) {
				drop := upstreamStream(noAnswer)
				w, spent := send(t, api, stream, func(g *managedTestGateway) {
					g.managed.responseWith.Store(&drop)
					g.managed.streamWith.Store(&drop)
				})
				h, charge := w.Header(), fmt.Sprintf("%.6f", float64(spent)/1e6)
				if w.Code < 400 || h.Get("x-agentcc-charge-known") != "true" || h.Get("x-agentcc-charge-billable") != "true" || h.Get("x-agentcc-charge") != charge || spent == 0 {
					t.Errorf("HTTP %d says known %q, billable %q, charge %q; the ledger has %d", w.Code, h.Get("x-agentcc-charge-known"), h.Get("x-agentcc-charge-billable"), h.Get("x-agentcc-charge"), spent)
				}
			})
		})
		for _, tc := range []struct {
			name  string
			after func(http.ResponseWriter)
		}{
			{"an error after words", func(w http.ResponseWriter) { fmt.Fprint(w, "data: "+brokenOff+"\n\n") }},
			{"a cut after words", cutConnection},
		} {
			t.Run(api+"/"+tc.name, func(t *testing.T) {
				answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"}}]}\n\n")
					w.(http.Flusher).Flush()
					tc.after(w)
				})
				w, spent := send(t, api, true, func(g *managedTestGateway) { g.managed.streamWith.Store(&answer) })
				said := lastFrame(t, w.Body.String())
				if charged, known := said["charged"].(bool); !known || charged != (spent > 0) || said["own_key"] != nil {
					t.Errorf("the last event says %v; the ledger has %d", said, spent)
				}
			})
		}
	}
}

// On an own key we charge nothing, and the last event says that the call ran there.
func TestACallOnAnOwnKeySaysWhoseKeyItWas(t *testing.T) {
	words := map[string]string{
		"chat":      "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"}}]}\n\n",
		"responses": "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\n",
		"messages":  "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"type\":\"message\",\"role\":\"assistant\",\"content\":[],\"usage\":{\"input_tokens\":3,\"output_tokens\":1}}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello\"}}\n\n",
	}
	for api, said := range words {
		id, model := "openai", "openai/gpt-4o-mini"
		if api == "messages" {
			id, model = "anthropic", "anthropic/claude-haiku-4-5"
		}
		send := func(t *testing.T, stream bool, status int) *httptest.ResponseRecorder {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.Method != http.MethodPost:
					fmt.Fprint(w, `{"data":[]}`)
				case status != http.StatusOK:
					w.WriteHeader(status)
					fmt.Fprint(w, chainOverloaded)
				default:
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, said)
					cutConnection(w)
				}
			}))
			t.Cleanup(upstream.Close)
			g := newOKGateway(t, func(cfg *config.Config, _ *tenant.OrgConfig) {
				p := cfg.Providers[id]
				p.BaseURL = upstream.URL
				cfg.Providers[id] = p
			})
			path, body := chargeRequest(api, model, stream)
			return g.send(t, path, "application/json", []byte(body))
		}
		bothShapes(t, func(t *testing.T, stream bool) {
			for _, status := range []int{400, 429, 529} {
				t.Run(fmt.Sprintf("%s/%d", api, status), func(t *testing.T) {
					w := send(t, stream, status)
					if w.Code < 400 || w.Header().Get("x-agentcc-charge-known") == "" {
						t.Errorf("HTTP %d does not say whether it was charged: %v", w.Code, w.Header())
					}
				})
			}
		})
		t.Run(api+"/a cut after words", func(t *testing.T) {
			w := send(t, true, http.StatusOK)
			if last := lastFrame(t, w.Body.String()); last["charged"] != false || last["own_key"] != true {
				t.Errorf("the last event says %v: %s", last, w.Body)
			}
		})
	}
}

// A prepaid key pays from its own balance, also for a call on the organization's key.
func TestACallOnAPrepaidKeySaysWhetherItsBalanceWasTaken(t *testing.T) {
	const words = "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"}}]%s}\n\n"
	for _, api := range []string{"chat", "messages"} {
		for _, tc := range []struct{ name, answer string }{
			{"with usage", fmt.Sprintf(words, `,"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}`)},
			{"without usage", fmt.Sprintf(words, "")},
			{"used nothing", fmt.Sprintf(words, `,"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}`)},
		} {
			t.Run(api+"/"+tc.name, func(t *testing.T) {
				org := ownKeyConfig(nil)
				org.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{"org-model": {InputPerMTok: 2, OutputPerMTok: 10}}}
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
					cfg.Auth.Keys[0].KeyType, cfg.Auth.Keys[0].CreditBalance = "managed", 10
				}})
				answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, tc.answer)
					cutConnection(w)
				})
				g.operator.streamWith.Store(&answer)
				path, body := chargeRequest(api, "org-model", true)
				w := dxRequest(g.srv, http.MethodPost, path, body, map[string]string{"Authorization": "Bearer " + managedOrgKey, "Content-Type": "application/json", "anthropic-version": "2023-06-01"})
				taken := 10_000_000 - g.srv.keyStore.Lookup(managedOrgKey).BalanceMicros()
				said := lastFrame(t, w.Body.String())
				if said["charged"] != (taken > 0) || said["own_key"] != true || (taken > 0) != (tc.name != "used nothing") {
					t.Errorf("the last event says %v; %d were taken from the key's balance: %s", said, taken, w.Body)
				}
			})
		}
	}
}

// A refusal before anything is sent is free, and says so on each API.
func TestARefusalBeforeACallSaysThatItIsFree(t *testing.T) {
	g := newOKGateway(t, func(*config.Config, *tenant.OrgConfig) {})
	for _, api := range []string{"chat", "messages", "responses"} {
		for _, stream := range []bool{false, true} {
			path, body := chargeRequest(api, "no-such-model", stream)
			w := g.send(t, path, "application/json", []byte(body))
			if w.Code < 400 || w.Header().Get("x-agentcc-charge-known") != "true" || w.Header().Get("x-agentcc-charge") != "0.000000" {
				t.Errorf("%s, stream %v: HTTP %d says known %q, charge %q", api, stream, w.Code, w.Header().Get("x-agentcc-charge-known"), w.Header().Get("x-agentcc-charge"))
			}
		}
	}
}

// The headers stay on a refusal whose other headers a guardrail policy of the key takes
// away.
func TestARefusalUnderAPolicySaysWhetherItWasCharged(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
		fmt.Fprint(w, brokenOff)
	}))
	defer upstream.Close()
	policy := &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": "false"})}}
	srv, _ := runtimePolicyServer(t, upstream.URL, policy, nil)
	for _, route := range []guardedRoute{guardedRoutes[0], guardedRoutes[1], guardedRoutes[3]} {
		for _, key := range []string{"a", "b"} { // with the policy, and without
			w := runtimePolicySend(srv, route, false, key)
			if w.Code < 400 || w.Header().Get("x-agentcc-charge-known") == "" {
				t.Errorf("%s with key %s: HTTP %d does not say whether it was charged: %v", route.name, key, w.Code, w.Header())
			}
		}
	}
}

// What is not settled, or whose charge is not known, is told as null, never as free: a
// caller that asks again after "false" would pay twice.
func TestABrokenStreamDoesNotCallAnUnknownChargeFree(t *testing.T) {
	for _, tc := range []struct {
		name, billing string
		evidence      models.ChargeEvidence
		prepaid       string // "" for no prepaid key, "0" for one whose balance was left alone, else what was taken
		charged       any
		ownKey        any
	}{
		{"credits, not settled", billingManaged, models.ChargeEvidence{}, "", nil, nil},
		{"credits, settled without a known amount", billingManaged, models.ChargeEvidence{Finalized: true, Billable: true}, "", nil, nil},
		{"credits, charged", billingManaged, models.ChargeEvidence{Finalized: true, Known: true, Billable: true, Micros: 1}, "", true, nil},
		{"credits, free", billingManaged, models.ChargeEvidence{Finalized: true, Known: true}, "", false, nil},
		{"an own key", billingBYOK, models.ChargeEvidence{}, "", false, true},
		{"a prepaid key, not settled", billingBYOK, models.ChargeEvidence{}, "0", nil, true},
		{"a prepaid key, charged", billingBYOK, models.ChargeEvidence{Finalized: true}, "0.000003", true, true},
		{"a prepaid key, not charged", billingBYOK, models.ChargeEvidence{Finalized: true}, "0", false, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["billing_mode"], rc.Billing.Charge = tc.billing, tc.evidence
			if tc.prepaid != "" {
				rc.Metadata["key_type"] = "managed"
			}
			if tc.prepaid > "0" {
				rc.Metadata["credits_used"] = tc.prepaid
			}
			said := chargeOfStream(rc)
			charged, there := said["charged"]
			if !there || charged != tc.charged || said["own_key"] != tc.ownKey {
				t.Errorf("says %v, want charged %v and own_key %v", said, tc.charged, tc.ownKey)
			}
		})
	}
	// A request that began on credits and ended on an own key may have been charged.
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["billing_mode"] = billingBYOK
	rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, CredentialType: models.CredentialManaged})
	if said := chargeOfStream(rc); said["charged"] != nil || said["own_key"] != true {
		t.Errorf("credits, then an own key: says %v, want null and own_key", said)
	}
	// Once it is settled, what the own key's provider took is not told as our charge.
	rc.AddAttempt(models.Attempt{Kind: models.AttemptFailover, CredentialType: models.CredentialBYOK, Billable: true, BilledCostMicros: 7})
	rc.Billing.Charge = models.ChargeEvidence{Finalized: true, Known: true, Billable: true, Micros: 7}
	if said := chargeOfStream(rc); said["charged"] != false || said["own_key"] != true {
		t.Errorf("credits for nothing, then an own key: says %v, want false and own_key", said)
	}
}
