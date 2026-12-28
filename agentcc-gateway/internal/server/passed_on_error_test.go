package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestErrorWithChargeKeepsTheEventAsItCame(t *testing.T) {
	charge := map[string]any{"charged": true, "own_key": true}
	const said = `"charged":true,"own_key":true`
	for _, tc := range []struct{ name, event, want string }{
		{"an error object", "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"a \\u00e9 }\"},\"request_id\":\"r\"}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"a \\u00e9 }\",\"metadata\":{" + said + "}},\"request_id\":\"r\"}\n\n"},
		{"with metadata", `data: {"error":{"metadata":{"raw":1},"code":5}}` + "\n\n", `data: {"error":{"metadata":{"raw":1,` + said + `},"code":5}}` + "\n\n"},
		{"with empty metadata", `data: {"error":{"metadata":{}}}` + "\n\n", `data: {"error":{"metadata":{` + said + `}}}` + "\n\n"},
		{"an empty error object", `data: {"error": {}}` + "\n\n", `data: {"error": {"metadata":{` + said + `}}}` + "\n\n"},
		{"metadata of another kind", `data: {"error":{"metadata":"m"}}` + "\n\n", `data: {"error":{"metadata":"m"}}` + "\n\n"},
		{"metadata that is null", `data: {"error":{"metadata":null,"code":5}}` + "\n\n", `data: {"error":{"metadata":{` + said + `},"code":5}}` + "\n\n"},
		{"the provider's own word", `data: {"error":{"metadata":{"charged":false,"raw":1,"own_key":[1, {"a":2}]}}}` + "\n\n", `data: {"error":{"metadata":{"charged":true,"raw":1,"own_key":true}}}` + "\n\n"},
		{"one of its words, twice", `data: {"error":{"metadata":{"charged":"no","raw":1,"ch\u0061rged":0}}}` + "\n\n", `data: {"error":{"metadata":{"charged":true,"raw":1,"ch\u0061rged":true,"own_key":true}}}` + "\n\n"},
		{"two objects of the name", `data: {"error":{"code":1},"error":{"code":2}}` + "\n\n", `data: {"error":{"code":1},"error":{"code":2,"metadata":{` + said + `}}}` + "\n\n"},
		{"blanks", `data:  { "error" : { "code" : 5 , "metadata" : { } } } ` + "\n\n", `data:  { "error" : { "code" : 5 , "metadata" : { ` + said + `} } } ` + "\n\n"},
		{"other lines", "\n: note\nid: 7\nevent: error\nretry: 3000\ndata: {\"error\":{\"code\":5}}\n: end\n\n", "\n: note\nid: 7\nevent: error\nretry: 3000\ndata: {\"error\":{\"code\":5,\"metadata\":{" + said + "}}}\n: end\n\n"},
		{"other line ends", "event: error\r\ndata: {\"error\":{\"code\":5}}\r\n\r\n", "event: error\r\ndata: {\"error\":{\"code\":5,\"metadata\":{" + said + "}}}\r\n\r\n"},
		{"a payload on several lines", "event: error\ndata: {\ndata:   \"error\": {\"metadata\":{\"charged\": [\ndata: 1], \"n\": 1.0\ndata:}\ndata: }}\n\n", "event: error\ndata: {\ndata:   \"error\": {\"metadata\":{\"charged\": true, \"n\": 1.0\ndata:,\"own_key\":true}\ndata: }}\n\n"},
		{"cut off after its payload", "event: error\ndata: {\"error\":{\"code\":5}}", "event: error\ndata: {\"error\":{\"code\":5,\"metadata\":{" + said + "}}}\n\n"},
		{"cut off after its last line", "data: {\"error\":{}}\r\n", "data: {\"error\":{\"metadata\":{" + said + "}}}\r\n\n"},
		{"cut off within its payload", "event: error\ndata: {\"error\":{\"code\":5}", "event: error\ndata: {\"error\":{\"code\":5}"},
		{"a string across two lines", "data: {\"error\":{\"a\":\"b\ndata: c\"}}\n\n", "data: {\"error\":{\"a\":\"b\ndata: c\"}}\n\n"},
		{"more than an object", "data: {\"error\":{}} x\n\n", "data: {\"error\":{}} x\n\n"},
		{"no error object", "event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"param\":null}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"param\":null,\"metadata\":{" + said + "}}\n\n"},
		{"response.failed", "event: response.failed\ndata: {\"type\":\"response.failed\",\"response\":{\"id\":\"x\",\"error\":{\"code\":\"c\"},\"n\":1.0}}\n\n",
			"event: response.failed\ndata: {\"type\":\"response.failed\",\"response\":{\"id\":\"x\",\"error\":{\"code\":\"c\",\"metadata\":{" + said + "}},\"n\":1.0}}\n\n"},
		{"no JSON", "event: error\ndata: overloaded\n\n", "event: error\ndata: overloaded\n\n"},
		{"no data", "{\"error\":1}\n", "{\"error\":1}\n"},
		{"a list", "data: [1]\n\n", "data: [1]\n\n"},
	} {
		got := string(errorWithCharge([]byte(tc.event), charge))
		if got != tc.want {
			t.Errorf("%s:\n%s\nwant\n%s", tc.name, got, tc.want)
		}
		if room := len(tc.event) + longestCharge; len(got) > room+len("\n\n") {
			t.Errorf("%s: takes %d bytes, more than the %d that a held stream leaves for it", tc.name, len(got), room)
		}
	}
}

// passedOnErrorCall streams one call on the organization's own provider, whose stream is
// sent, and tells what the key's balance lost and how long the call took. The key is a
// prepaid one ("managed") or an ordinary one ("byok").
func passedOnErrorCall(t *testing.T, api, keyType string, headers map[string]string, sent func(w http.ResponseWriter, done <-chan struct{})) (body string, taken int64, took time.Duration) {
	t.Helper()
	done := make(chan struct{})
	defer close(done)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		sent(w, done)
	}))
	t.Cleanup(upstream.Close)
	id, model := "openai", "openai/gpt-4o-mini"
	if api == "messages" {
		id, model = "anthropic", "anthropic/claude-haiku-4-5"
	}
	g := newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
		p := cfg.Providers[id]
		p.BaseURL = upstream.URL
		cfg.Providers[id] = p
		cfg.Auth.Keys[0].KeyType, cfg.Auth.Keys[0].CreditBalance = keyType, 10
		price := &tenant.CustomPricing{InputPerMTok: 2, OutputPerMTok: 10}
		org.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{model: price, model[strings.Index(model, "/")+1:]: price}}
	})
	h := g.srv.handlers // with the plugin that takes from a prepaid balance
	h.engine = pipeline.NewEngine(authplugin.New(h.keyStore, true), costplugin.New(true, okModelDB().Load, h.tenantStore, nil), creditsplugin.New(true, h.keyStore))
	path, request := chargeRequest(api, model, true)
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(request))
	r.Header.Set("Authorization", "Bearer "+okOrgKey)
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("anthropic-version", "2023-06-01")
	for name, value := range headers {
		r.Header.Set(name, value)
	}
	w, start := httptest.NewRecorder(), time.Now()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	return w.Body.String(), 10_000_000 - g.srv.keyStore.Lookup(okOrgKey).BalanceMicros(), time.Since(start)
}

const (
	passedOnMessagesWords  = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"type\":\"message\",\"role\":\"assistant\",\"content\":[],\"usage\":{\"input_tokens\":1000,\"output_tokens\":1}}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello\"}}\n\n"
	passedOnResponsesWords = "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\n"
)

// The provider's own error event says whether the call was charged, and all else goes out
// as the provider sent it.
func TestAPassedOnErrorSaysWhetherTheCallWasCharged(t *testing.T) {
	const charge = `"metadata":{"charged":%v,"own_key":true}`
	for _, tc := range []struct {
		name, api, words, event, want string
	}{
		{"named", "messages", passedOnMessagesWords, "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"," + charge + "}}\n\n"},
		{"without a name", "messages", passedOnMessagesWords, "data: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n",
			"data: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"," + charge + "}}\n\n"},
		{"flat", "responses", passedOnResponsesWords, "event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"down\"}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"down\"," + charge + "}\n\n"},
		{"without a type", "responses", passedOnResponsesWords, "data: {\"error\":{\"message\":\"down\"}}\n\n", "data: {\"error\":{\"message\":\"down\"," + charge + "}}\n\n"},
		{"response.failed", "responses", passedOnResponsesWords,
			"event: response.failed\ndata: {\"type\":\"response.failed\",\"response\":{\"id\":\"r\",\"status\":\"failed\",\"error\":{\"code\":\"server_error\",\"message\":\"down\"},\"usage\":{\"input_tokens\":1000,\"output_tokens\":5,\"total_tokens\":1005}}}\n\n",
			"event: response.failed\ndata: {\"type\":\"response.failed\",\"response\":{\"id\":\"r\",\"status\":\"failed\",\"error\":{\"code\":\"server_error\",\"message\":\"down\"," + charge + "},\"usage\":{\"input_tokens\":1000,\"output_tokens\":5,\"total_tokens\":1005}}}\n\n"},
	} {
		t.Run(tc.api+"/"+tc.name, func(t *testing.T) {
			body, taken, _ := passedOnErrorCall(t, tc.api, "managed", nil, func(w http.ResponseWriter, _ <-chan struct{}) { fmt.Fprint(w, tc.words+tc.event) })
			if want := tc.words + fmt.Sprintf(tc.want, taken > 0); taken == 0 || !strings.HasPrefix(body, want) {
				t.Errorf("%d were taken from the balance; got\n%s\nwant\n%s", taken, body, want)
			}
			withCost, _, _ := passedOnErrorCall(t, tc.api, "managed", map[string]string{"x-agentcc-include-metadata": "true"}, func(w http.ResponseWriter, _ <-chan struct{}) { fmt.Fprint(w, tc.words+tc.event) })
			if !strings.Contains(withCost, fmt.Sprintf(charge, true)) {
				t.Errorf("with the metadata at the end: %s", withCost)
			}
			// We charge nothing for a call of an ordinary key on an own provider.
			if body, _, _ := passedOnErrorCall(t, tc.api, "byok", nil, func(w http.ResponseWriter, _ <-chan struct{}) { fmt.Fprint(w, tc.words+tc.event) }); !strings.HasPrefix(body, tc.words+tc.event) {
				t.Errorf("an ordinary key: got\n%s\nwant it as it came", body)
			}
		})
	}
}

// A provider that leaves its stream open after its error does not keep the error back, and
// what it still sends goes out in its order.
func TestAPassedOnErrorDoesNotWaitForAProviderThatGoesOn(t *testing.T) {
	const event, later = "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n", ": still here\n\n"
	for _, api := range []string{"messages", "responses"} {
		words := map[string]string{"messages": passedOnMessagesWords, "responses": passedOnResponsesWords}[api]
		body, _, took := passedOnErrorCall(t, api, "managed", map[string]string{"x-agentcc-timeout": "2500ms"}, func(w http.ResponseWriter, done <-chan struct{}) {
			fmt.Fprint(w, words+event+later)
			w.(http.Flusher).Flush()
			<-done
		})
		if !strings.HasPrefix(body, words+event+later) || took < 2*time.Second {
			t.Errorf("%s: after %s got\n%s", api, took, body)
		}
	}
}

// In a stream that is held for a check, the error waits behind the answer. When the check
// could not read the answer, the error goes out alone. Both say what was charged.
func TestAPassedOnErrorInAHeldStreamSaysItsCharge(t *testing.T) {
	const words, event = "data: words\n\n", `data: {"error":{"message":"down"}}` + "\n\n"
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["billing_mode"], rc.Metadata["key_type"] = billingBYOK, "managed" // a prepaid key
	rc.Billing.Charge.Finalized = true
	const want = `data: {"error":{"message":"down","metadata":{"charged":false,"own_key":true}}}` + "\n\n"
	for _, read := range []bool{true, false} {
		client := httptest.NewRecorder()
		held := newHeldStream(rc, client, new(heldMemory))
		errs := newPassedOnErrors(held, held, rc)
		_, _ = errs.Write([]byte(words))
		held.failedWith([]byte(event))
		errs.failed()
		_, _ = errs.Write([]byte(event))
		if errs.timer != nil {
			t.Error("the error does not wait for the settlement, and the client gets nothing before it")
		}
		holdTail(held, errs.ended())
		held.beforeChecks(rc, read)
		errs.settled(rc)
		held.chargeFailure(rc)
		if client.Body.Len() != 0 {
			t.Errorf("sent before the checks: %s", client.Body)
		}
		settleHeldStream(held, rc, func(*models.APIError) []byte { return nil })
		if got := client.Body.String(); got != map[bool]string{true: words + want, false: want}[read] {
			t.Errorf("answer read %v: got\n%s", read, got)
		}
	}
}

// A held stream that fits into its limit when its checks run goes out whole, also when what
// the gateway writes into it afterwards takes it over the limit.
func TestAHeldStreamIsNotCutAfterItsChecks(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["billing_mode"], rc.Metadata["key_type"] = billingBYOK, "managed" // a prepaid key
	rc.Billing.Charge.Finalized = true
	for name, event := range map[string]string{
		"cut off":              `data: {"error":{"message":"down"}}`,
		"whole":                `data: {"error":{"message":"down"}}` + "\n\n",
		"many words like ours": `data: {"error":{"metadata":{` + strings.Repeat(`"charged":0,`, 20) + `"a":1}}}` + "\n\n",
	} {
		want := string(errorWithCharge([]byte(event), chargeOfStream(rc)))
		for left := range 4 {
			client := httptest.NewRecorder()
			held := newHeldStream(rc, client, new(heldMemory))
			errs := newPassedOnErrors(held, held, rc)
			words := strings.Repeat("w", maxHeldStreamBytes-len(event)-longestCharge-left)
			_, _ = errs.Write([]byte(words))
			errs.failed()
			_, _ = errs.Write([]byte(event))
			holdTail(held, errs.ended())
			held.beforeChecks(rc, true)
			errs.settled(rc)
			settleHeldStream(held, rc, func(*models.APIError) []byte { return nil })
			if got := client.Body.String(); got != words+want {
				t.Errorf("%s, %d bytes below the limit: %d bytes went out, want %d", name, left, len(got), len(words)+len(want))
			}
		}
	}
	// Before the checks the limit holds.
	client := httptest.NewRecorder()
	held := newHeldStream(rc, client, new(heldMemory))
	_, _ = held.Write(make([]byte, maxHeldStreamBytes))
	_, _ = held.Write([]byte("w"))
	if !held.over || held.buf.Len() != 0 {
		t.Error("more than the limit is held")
	}
}

// passedOnFlood is one event with 64 KiB of the model's text.
func passedOnFlood(api string) string {
	text := strings.Repeat("word ", 13108)
	if api == "messages" {
		return "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n"
	}
	return "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"" + text + "\"}\n\n"
}

const passedOnTooMany = maxHeldStreamBytes>>16 + 1 // of passedOnFlood

// What a provider sends while its error waits is kept up to a limit. Then all goes out as
// it came, in its order, and nothing is kept any more.
func TestAPassedOnErrorDoesNotKeepWhatTheProviderSendsWithoutALimit(t *testing.T) {
	const event = "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n"
	for _, api := range []string{"messages", "responses"} {
		flood := passedOnFlood(api)
		words := map[string]string{"messages": passedOnMessagesWords, "responses": passedOnResponsesWords}[api]
		for _, times := range []int{2, passedOnTooMany} {
			body, taken, _ := passedOnErrorCall(t, api, "managed", nil, func(w http.ResponseWriter, _ <-chan struct{}) {
				fmt.Fprint(w, words+event+strings.Repeat(flood, times)+event)
			})
			marked := strings.Count(body, `"charged":true`)
			if taken == 0 || !strings.HasPrefix(body, words+"event: error\n") || strings.Count(body, flood) != times {
				t.Errorf("%s, %d events: %d taken, %d bytes came", api, times, taken, len(body))
			}
			if within := times < passedOnTooMany; within != (marked == 2) || !within && !strings.HasPrefix(body, words+event+flood) {
				t.Errorf("%s, %d events: %d of 2 errors say what was charged", api, times, marked)
			}
		}
	}
}

func TestWhatWaitsOfAStreamIsBounded(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["billing_mode"], rc.Metadata["key_type"] = billingBYOK, "managed" // a prepaid key
	client := httptest.NewRecorder()
	errs := newPassedOnErrors(client, client, rc)
	errs.held = true // no timer: only the size lets it go
	errs.failed()
	sent, most := 0, 0
	for sent <= maxHeldStreamBytes+100 {
		n, err := errs.Write([]byte(":\n\n"))
		if err != nil {
			t.Fatal(err)
		}
		sent += n
		most = max(most, len(errs.waiting.parts))
	}
	if most > 2 {
		t.Errorf("%d pieces were kept for the events between errors", most)
	}
	if !errs.open || errs.waiting.parts != nil || client.Body.Len() != sent {
		t.Errorf("%d bytes were sent, %d came, %d still wait", sent, client.Body.Len(), errs.waiting.size)
	}
}

// With x-agentcc-include-metadata the last event waits for the metadata, and what the
// provider sends after it waits behind it: an error among that says what was charged too,
// and more than the limit goes out as it came.
func TestWhatFollowsTheLastEventOfAResponse(t *testing.T) {
	const (
		last  = "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r\",\"status\":\"completed\",\"usage\":{\"input_tokens\":1000,\"output_tokens\":5,\"total_tokens\":1005}}}\n\n"
		event = "event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"down\"}\n\n"
		done  = "data: [DONE]\n\n"
	)
	flood := passedOnFlood("responses")
	header := map[string]string{"x-agentcc-include-metadata": "true"}
	// We charge nothing for a call of an ordinary key on an own provider.
	if body, _, _ := passedOnErrorCall(t, "responses", "byok", header, func(w http.ResponseWriter, _ <-chan struct{}) {
		fmt.Fprint(w, passedOnResponsesWords+last+event+done)
	}); !strings.Contains(body, "agentcc_metadata") || !strings.HasSuffix(body, event+done) {
		t.Errorf("an ordinary key: %s", body)
	}
	for _, times := range []int{0, 2, passedOnTooMany} {
		sent := passedOnResponsesWords + last + strings.Repeat(flood, times) + event + done
		body, taken, _ := passedOnErrorCall(t, "responses", "managed", header, func(w http.ResponseWriter, _ <-chan struct{}) { fmt.Fprint(w, sent) })
		if taken == 0 || strings.Count(body, flood) != times || strings.Count(body, done) != 1 {
			t.Errorf("%d events: %d taken, %d bytes came", times, taken, len(body))
		}
		if times == passedOnTooMany {
			if body != sent {
				t.Errorf("%d events: not as it came", times)
			}
			continue
		}
		if !strings.Contains(body, "agentcc_metadata") || !strings.Contains(body, `"message":"down","metadata":{"charged":true,"own_key":true}}`) {
			t.Errorf("%d events: no metadata, or an error that does not say what was charged: %.900s", times, body)
		}
	}
}
