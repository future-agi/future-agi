package main

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// The running gateway prices a model its price list lacks at the cost the
// response states, and from fallback_catalogue_url once that list is fetched.
func TestGatewayPricesFromTheFallbacks(t *testing.T) {
	var list strings.Builder
	list.WriteString("{")
	for i := range len(modeldb.BundledModels) { // the syncer refuses a list much shorter than the bundled one
		fmt.Fprintf(&list, `"filler-%d":{"litellm_provider":"filler","mode":"chat","input_cost_per_token":1,"output_cost_per_token":1},`, i)
	}
	list.WriteString(`"acme/listed-model":{"litellm_provider":"acme","mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":2e-6}}`)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/list.json" {
			_, _ = io.WriteString(w, list.String())
			return
		}
		fmt.Fprint(w, `{"id":"x","object":"chat.completion","created":1,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],`+
			`"usage":{"prompt_tokens":1000,"completion_tokens":100,"total_tokens":1100,"cost":0.5}}`)
	}))
	t.Cleanup(upstream.Close)

	const key = "sk-agentcc-price-fallback-test"
	g := startReadinessGateway(t, `server: {host: 127.0.0.1, port: %d}
auth: {enabled: true, keys: [{name: t, key: `+key+`, owner: t, key_type: internal}]}
model_database: {catalogue_url: "", fallback_catalogue_url: "`+upstream.URL+`/list.json"}
providers:
  acme: {base_url: "`+upstream.URL+`", api_format: openai, api_key: fake, models: [listed-model, nobody-lists-this]}
`)
	price := func(model string) string {
		req, _ := http.NewRequest(http.MethodPost, g.url+"/v1/chat/completions",
			strings.NewReader(`{"model":"`+model+`","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		_, _ = io.Copy(io.Discard, resp.Body)
		return resp.Header.Get("x-agentcc-cost") + " " + resp.Header.Get("x-agentcc-cost-source")
	}
	for deadline := time.Now().Add(15 * time.Second); g.get("/readyz") != http.StatusOK; time.Sleep(50 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("gateway is not ready")
		}
	}
	if got := price("nobody-lists-this"); got != "0.500000 provider_reported" {
		t.Errorf("model no list has = %q, want the response's 0.500000", got)
	}
	got := price("listed-model")
	for deadline := time.Now().Add(10 * time.Second); got != "0.001200 catalogue" && time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
		got = price("listed-model")
	}
	if got != "0.001200 catalogue" {
		t.Errorf("model only the second list has = %q, want 0.001200 catalogue", got)
	}
}
