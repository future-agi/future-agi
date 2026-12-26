package guardrails_test

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// A stream attempt that waits for a slot reads the request's messages when it
// gets one. By then a fallback can be under way, whose checks mask the same
// request. The attempt sends the messages it was given. Run with -race.
func TestAMaskDuringAnotherAttemptLeavesItsMessages(t *testing.T) {
	sent := make(chan string, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		sent <- string(body)
		_, _ = io.WriteString(w, "data: [DONE]\n\n")
	}))
	defer upstream.Close()
	provider, err := openai.New("first", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic", MaxConcurrent: 1})
	if err != nil {
		t.Fatal(err)
	}
	mask := map[string]g.Guardrail{"pii-detection": pii.New(map[string]interface{}{"remediation": "mask"})}
	plugin := acceptancePlugin(t, false, `{"checks":{"pii-detection":{"enabled":true,"action":"log","confidence_threshold":0.5}}}`, mask)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	const email = "alice@example.com"
	for range 10 {
		rc := acceptanceRC()
		rc.Request.Messages = nil
		for range 200 {
			rc.Request.Messages = append(rc.Request.Messages, models.Message{Role: "user", Content: json.RawMessage(`"write to ` + email + `"`)})
		}
		if err := provider.Admission().Acquire(ctx); err != nil {
			t.Fatal(err)
		}
		chunks, errs := provider.StreamChatCompletion(ctx, rc.Request)
		provider.Admission().Release(ctx)
		result := plugin.ProcessRequest(ctx, rc)
		if n := strings.Count(<-sent, email); n != 200 {
			t.Errorf("the attempt sent %d of its 200 messages as they were", n)
		}
		for range chunks {
		}
		<-errs
		masked, _ := json.Marshal(rc.Request.Messages)
		if result.Action != pipeline.Continue || strings.Contains(string(masked), email) {
			t.Errorf("the request is not masked: %+v", result)
		}
		rc.Release()
	}
}
