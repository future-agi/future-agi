package providers_test

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/providers/twelvelabs"
	"github.com/futureagi/agentcc-gateway/internal/translation/responses"
)

// An input_file with a file_url, asked of each adapter behind /v1/responses: the link is
// in the body that goes out, or the answer names the file, or the call is refused before
// anything is sent. A file that is lost without a word is none of them.
func TestInputFileURLIsSentNamedOrRefused(t *testing.T) {
	const (
		link   = "https://files.test/invoice.pdf"
		before = "What is the total on this invoice?"
		after  = "Answer in euros."
	)
	var mu sync.Mutex
	var sent []string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if strings.Contains(r.URL.Path, "copilot_internal") {
			fmt.Fprintf(w, `{"token":"t","expires_at":%d}`, time.Now().Add(time.Hour).Unix())
			return
		}
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		sent = append(sent, string(body))
		mu.Unlock()
		_, _ = io.WriteString(w, `{}`)
	}))
	defer upstream.Close()
	cfg := config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", AWSAccessKeyID: "a", AWSSecretAccessKey: "b", AWSRegion: "us-east-1", DefaultTimeout: time.Minute, MaxConcurrent: 10}
	toHere := &http.Client{Transport: toUpstream{strings.TrimPrefix(upstream.URL, "http://")}}

	type chatter interface {
		ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
	}
	oa := built[*openai.Provider](t)(openai.New("openai", cfg))
	amazon := built[*bedrock.Provider](t)(bedrock.New("bedrock", cfg))
	for _, tc := range []struct {
		name, model string
		adapter     chatter
		way         string
		want        string // in the body that is sent
	}{
		{"Claude", "claude-sonnet-5", built[*anthropic.Provider](t)(anthropic.New("anthropic", cfg)), "sent",
			`"messages":[{"role":"user","content":[{"type":"text","text":"` + before + `"},{"type":"document","source":{"type":"url","url":"` + link + `"}},{"type":"text","text":"` + after + `"}]}]`},
		{"Gemini", "gemini-3.8-flash", built[*gemini.Provider](t)(gemini.New("gemini", cfg)), "sent",
			`"contents":[{"role":"user","parts":[{"text":"` + before + `"},{"fileData":{"mimeType":"application/pdf","fileUri":"` + link + `"}},{"text":"` + after + `"}]}]`},
		{"OpenAI", "m", oa, "sent", `"file_url":"` + link + `"`},
		{"OpenAI over Responses", "m", overResponses{oa}, "refused", ""},
		{"Azure", "m", built[*azure.Provider](t)(azure.New("azure", cfg)), "sent", `"file_url":"` + link + `"`},
		{"Copilot", "m", accountpool.NewCopilotUpstreamProvider("t", []string{"read:user"}, "", "", toHere), "sent", `"file_url":"` + link + `"`},
		{"Codex", "gpt-5.3-codex", accountpool.NewCodexUpstreamProvider("t", "a", "", toHere), "named", before},
		{"Cohere", "command-a-03-2025", built[*cohere.Provider](t)(cohere.New("cohere", cfg)), "named", before},
		{"Bedrock", "anthropic.claude-sonnet-5-v1:0", amazon, "named", before},
		{"Bedrock Converse", "us.amazon.nova-pro-v1:0", amazon, "named", before},
		{"TwelveLabs", "pegasus1.5", built[*twelvelabs.Provider](t)(twelvelabs.New("twelvelabs", cfg)), "refused", ""},
		{"an A2A agent", "a2a/agent", a2a.NewProvider(a2a.NewRegistry(map[string]a2a.AgentConfig{"agent": {URL: upstream.URL}})), "refused", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req, drops, err := responses.New().RequestToCanonical([]byte(`{"model":"` + tc.model + `","input":[{"role":"user","content":[` +
				`{"type":"input_text","text":"` + before + `"},{"type":"input_file","file_url":"` + link + `"},{"type":"input_text","text":"` + after + `"}]}]}`))
			if err != nil || len(drops) != 0 {
				t.Fatalf("drops %q, error %v", drops, err)
			}
			req.TranslatedFrom = "responses" // as the handler does
			mu.Lock()
			sent = nil
			mu.Unlock()
			var forms models.SentForms
			forms.Set(models.SentForm{Request: req})
			_, err = tc.adapter.ChatCompletion(models.WithSentForms(t.Context(), &forms), req)

			mu.Lock()
			body := strings.Join(sent, "\n")
			mu.Unlock()
			named := slices.Clone(forms.Get().LeftOut)
			if p, ok := tc.adapter.(interface {
				ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
			}); ok {
				_, route := p.ChatRouteDrops(req)
				named = append(named, models.RouteNotes(req, route)...)
			}
			way := "lost"
			var refusal *models.APIError
			switch {
			case strings.Contains(body, link):
				way = "sent"
			case body == "" && errors.As(err, &refusal) && refusal.Status == http.StatusBadRequest:
				way = "refused"
			case body != "" && slices.Contains(named, "file"):
				way = "named"
			}
			if way != tc.way || !strings.Contains(body, tc.want) {
				t.Errorf("the file is %s, want %s\nsent %s\nwant %s\nnamed %q, error %v", way, tc.way, body, tc.want, named, err)
			}
			if way == "sent" && slices.Contains(named, "file") {
				t.Errorf("the file is sent and named as left out: %q", named)
			}
		})
	}
}

// overResponses is an OpenAI adapter whose chat calls go to the Responses API.
type overResponses struct{ *openai.Provider }

func (p overResponses) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return p.ChatCompletionViaResponses(ctx, req)
}
