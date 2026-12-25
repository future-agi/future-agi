package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	azureprov "github.com/futureagi/agentcc-gateway/internal/providers/azure"
)

// A chat request with tools that Azure refuses and the gateway sends again over the
// Responses API is one request: one cost, by its tokens, and one row in the logs.
func TestAzureToolsOverResponsesCostAndLogOnce(t *testing.T) {
	db := testModelDBPtr().Load()
	info, ok := db.Get("gpt-5.5")
	if !ok {
		t.Fatal("no price for gpt-5.5")
	}
	want := 120*info.Pricing.InputPerToken + 40*info.Pricing.OutputPerToken
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			openAI := &openAIUpstream{hits: map[string]int{}}
			// The deployment has the name gpt-5.5, and GPT-6.2 Sol is behind it.
			ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.URL.Path == "/openai/v1/responses":
					r.URL.Path = "/v1/responses"
				case strings.HasSuffix(r.URL.Path, "/deployments/gpt-5.5/chat/completions"):
					r.URL.Path = "/v1/chat/completions"
				}
				raw, _ := io.ReadAll(r.Body)
				r.Body = io.NopCloser(bytes.NewReader(bytes.Replace(raw, []byte(`"model":"gpt-5.5"`), []byte(`"model":"gpt-6.2-sol"`), 1)))
				openAI.ServeHTTP(w, r)
			}))
			t.Cleanup(ts.Close)
			provider, err := azureprov.New("azure", config.ProviderConfig{BaseURL: ts.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			if _, open := any(provider).(providers.ResponsesProvider); open {
				t.Error("an Azure entry serves the gateway's own /v1/responses")
			}
			seen, row := pricedCallOn(t, provider, chatToolBody("gpt-5.5", stream, ""), stream)
			checkHits(t, openAI, 1, 1)
			if want == 0 || seen != fmt.Sprintf("%.6f", want) || math.Abs(row.Cost-want) > 1e-9 {
				t.Errorf("cost %s, logged %v; want %.6f", seen, row.Cost, want)
			}
			row.Cost = 0
			if row.PromptTokens != 120 || row.CompletionTokens != 40 || row.StatusCode != http.StatusOK {
				t.Errorf("logged %+v", row)
			}
			var sent struct {
				Tools []json.RawMessage `json:"tools"`
			}
			if err := json.Unmarshal(openAI.body("/v1/responses"), &sent); err != nil || len(sent.Tools) != 1 {
				t.Errorf("sent %s", openAI.body("/v1/responses"))
			}
		})
	}
}
