package providers_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/deepgram"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/providers/systemone"
	"github.com/futureagi/agentcc-gateway/internal/providers/twelvelabs"
)

// tooManyEntries is below every size limit, also that of one stream event, and none of its entries is a struct of
// the answer, so an adapter that decodes it refuses it with another error.
var tooManyEntries = `{"unknown":[` + strings.Repeat("1,", 510_000) + `1]}`

// toUpstream sends every call to the test's own server.
type toUpstream struct{ host string }

func (u toUpstream) RoundTrip(r *http.Request) (*http.Response, error) {
	r = r.Clone(r.Context())
	r.URL.Scheme, r.URL.Host = "http", u.host
	return http.DefaultTransport.RoundTrip(r)
}

func built[P any](t *testing.T) func(P, error) P {
	return func(p P, err error) P {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
}

func drained(chunks <-chan models.StreamChunk, errs <-chan error) error {
	for range chunks {
	}
	return <-errs
}

// The calls of the adapters stop an answer that would need too much memory, and end as a
// call whose answer they cannot read. The packages of video and of Vertex AI have their own.
func TestAdaptersStopAnAnswerOfTooManyEntries(t *testing.T) {
	stream := false
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if strings.Contains(r.URL.Path, "copilot_internal") {
			fmt.Fprintf(w, `{"token":"t","expires_at":%d}`, time.Now().Add(time.Hour).Unix())
			return
		}
		if stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: ", tooManyEntries, "\n\ndata: [DONE]\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, tooManyEntries)
	}))
	defer upstream.Close()
	cfg := config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", AWSAccessKeyID: "a", AWSSecretAccessKey: "b", AWSRegion: "us-east-1", DefaultTimeout: time.Minute, MaxConcurrent: 10}
	oa := built[*openai.Provider](t)(openai.New("openai", cfg))
	az := built[*azure.Provider](t)(azure.New("azure", cfg))
	an := built[*anthropic.Provider](t)(anthropic.New("anthropic", cfg))
	ge := built[*gemini.Provider](t)(gemini.New("gemini", cfg))
	co := built[*cohere.Provider](t)(cohere.New("cohere", cfg))
	be := built[*bedrock.Provider](t)(bedrock.New("bedrock", cfg))
	dg := built[*deepgram.Provider](t)(deepgram.New("deepgram", cfg))
	tl := built[*twelvelabs.Provider](t)(twelvelabs.New("twelvelabs", cfg))

	ctx := context.Background()
	chat := func(model string) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{Model: model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	}
	codex := accountpool.NewCodexUpstreamProvider("t", "a", "", &http.Client{Transport: toUpstream{strings.TrimPrefix(upstream.URL, "http://")}})
	copilot := accountpool.NewCopilotUpstreamProvider("t", []string{"read:user"}, "", "", &http.Client{Transport: toUpstream{strings.TrimPrefix(upstream.URL, "http://")}})
	so := built[*systemone.Provider](t)(systemone.NewForDialect("systemone", cfg, systemone.Generic))
	decision := func(questions string) *models.DecisionRequest {
		req, apiErr := models.ParseDecisionRequest([]byte(`{"model":"m","state":"a","input":"a","questions":` + questions + `}`))
		if apiErr != nil {
			t.Fatal(apiErr)
		}
		return req
	}
	embedding := &models.EmbeddingRequest{Model: "m", Input: json.RawMessage(`"a"`)}
	image := &models.ImageRequest{Model: "m", Prompt: "a"}
	audio := &models.TranscriptionRequest{Model: "m", FileData: []byte("a"), FileName: "a.wav"}
	body := []byte(`{"model":"m"}`)

	calls := map[string]func() error{
		"openai chat":                func() error { _, err := oa.ChatCompletion(ctx, chat("m")); return err },
		"openai chat over responses": func() error { _, err := oa.ChatCompletionViaResponses(ctx, chat("m")); return err },
		"openai completions": func() error {
			_, err := oa.TextCompletion(ctx, &models.CompletionRequest{Model: "m", Prompt: json.RawMessage(`"a"`)})
			return err
		},
		"openai embeddings":    func() error { _, err := oa.CreateEmbedding(ctx, embedding); return err },
		"openai image":         func() error { _, err := oa.CreateImage(ctx, image); return err },
		"openai transcription": func() error { _, err := oa.CreateTranscription(ctx, audio); return err },
		"openai translation": func() error {
			_, err := oa.CreateTranslation(ctx, &models.TranslationRequest{Model: "m", FileData: []byte("a"), FileName: "a.wav"})
			return err
		},
		"openai ocr": func() error {
			_, err := oa.OCR(ctx, &models.OCRRequest{Model: "m"})
			return err
		},
		"openai responses":    func() error { _, _, err := oa.CreateResponse(ctx, body); return err },
		"openai get response": func() error { _, _, err := oa.GetResponse(ctx, "resp_1"); return err },
		"openai assistants": func() error {
			_, _, _, err := oa.ProxyAssistantsRequest(ctx, "POST", "/v1/threads", body, url.Values{})
			return err
		},
		"openai vector stores": func() error {
			_, _, _, err := oa.ProxyVectorStoresRequest(ctx, "POST", "/v1/vector_stores", body, url.Values{})
			return err
		},
		"openai models":       func() error { _, err := oa.ListModels(ctx); return err },
		"azure chat":          func() error { _, err := az.ChatCompletion(ctx, chat("m")); return err },
		"azure embeddings":    func() error { _, err := az.CreateEmbedding(ctx, embedding); return err },
		"azure image":         func() error { _, err := az.CreateImage(ctx, image); return err },
		"azure transcription": func() error { _, err := az.CreateTranscription(ctx, audio); return err },
		"azure responses":     func() error { _, _, err := az.CreateResponse(ctx, body); return err },
		"azure models":        func() error { _, err := az.ListModels(ctx); return err },
		"anthropic chat":      func() error { _, err := an.ChatCompletion(ctx, chat("m")); return err },
		"anthropic messages":  func() error { _, _, _, err := an.CreateAnthropicMessage(ctx, body, nil); return err },
		"anthropic tokens":    func() error { _, _, _, err := an.CountAnthropicTokens(ctx, body, nil); return err },
		"gemini chat":         func() error { _, err := ge.ChatCompletion(ctx, chat("m")); return err },
		"gemini native":       func() error { _, _, _, err := ge.GenerateContent(ctx, "m", body, nil); return err },
		"gemini embeddings":   func() error { _, err := ge.CreateEmbedding(ctx, embedding); return err },
		"gemini image":        func() error { _, err := ge.CreateImage(ctx, image); return err },
		"gemini speech": func() error {
			_, _, err := ge.CreateSpeech(ctx, &models.SpeechRequest{Model: "m", Input: "a", Voice: "alloy"})
			return err
		},
		"cohere chat":       func() error { _, err := co.ChatCompletion(ctx, chat("m")); return err },
		"cohere embeddings": func() error { _, err := co.CreateEmbedding(ctx, embedding); return err },
		"cohere rerank": func() error {
			_, err := co.Rerank(ctx, &models.RerankRequest{Model: "m", Query: "q", Documents: []string{"a"}})
			return err
		},
		"bedrock claude":   func() error { _, err := be.ChatCompletion(ctx, chat("anthropic.claude-3")); return err },
		"bedrock converse": func() error { _, err := be.ChatCompletion(ctx, chat("amazon.nova-pro")); return err },
		"gemini embeddings of a list": func() error {
			_, err := ge.CreateEmbedding(ctx, &models.EmbeddingRequest{Model: "m", Input: json.RawMessage(`["a","b"]`)})
			return err
		},
		"twelvelabs chat": func() error {
			req := chat("pegasus1.5")
			req.Messages[0].Content = json.RawMessage(`"What is in https://example.com/v.mp4 ?"`)
			_, err := tl.ChatCompletion(ctx, req)
			return err
		},
		"deepgram": func() error { _, err := dg.CreateTranscription(ctx, audio); return err },
		"twelvelabs embeddings": func() error {
			_, err := tl.CreateEmbedding(ctx, &models.EmbeddingRequest{Model: "marengo3.0", Input: json.RawMessage(`"a"`)})
			return err
		},
	}
	streams := map[string]func() error{
		"openai chat":                func() error { return drained(oa.StreamChatCompletion(ctx, chat("m"))) },
		"openai chat over responses": func() error { return drained(oa.StreamChatCompletionViaResponses(ctx, chat("m"))) },
		"azure chat":                 func() error { return drained(az.StreamChatCompletion(ctx, chat("m"))) },
		"anthropic chat":             func() error { return drained(an.StreamChatCompletion(ctx, chat("m"))) },
		"cohere chat":                func() error { return drained(co.StreamChatCompletion(ctx, chat("m"))) },
		"gemini chat":                func() error { return drained(ge.StreamChatCompletion(ctx, chat("m"))) },
		"copilot":                    func() error { return drained(copilot.StreamChatCompletion(ctx, chat("gpt-4o"))) },
		"codex": func() error {
			return drained(codex.StreamChatCompletion(ctx, chat("m")))
		},
		"codex, whole": func() error {
			_, err := codex.ChatCompletion(ctx, chat("m"))
			return err
		},
	}
	check := func(t *testing.T, call func() error) {
		err := call()
		if err == nil || !strings.Contains(err.Error(), answer.ErrTooManyEntries.Error()) && !strings.Contains(err.Error(), "more entries than the gateway reads") {
			t.Fatalf("got %v", err)
		}
		var apiErr *models.APIError
		if errors.As(err, &apiErr) && apiErr.Status != http.StatusBadGateway {
			t.Errorf("HTTP %d, want 502", apiErr.Status)
		}
	}
	for name, call := range calls {
		t.Run(name, func(t *testing.T) { check(t, call) })
	}
	// These have an error of their own for an answer that they cannot read.
	for name, call := range map[string]func() error{
		"copilot": func() error { _, err := copilot.ChatCompletion(ctx, chat("gpt-4o")); return err },
		"openai decision": func() error {
			_, err := oa.CreateDecision(ctx, decision(`[{"id":"q","question":"a?","type":"boolean"}]`))
			return err
		},
		"systemone": func() error {
			_, err := so.SystemOne(ctx, decision(`{"q":{"question":"a?","type":"boolean"}}`))
			return err
		},
	} {
		t.Run(name, func(t *testing.T) {
			var apiErr *models.APIError
			if err := call(); !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway || !strings.HasSuffix(apiErr.Code, "_invalid_response") {
				t.Fatalf("got %v", err)
			}
		})
	}
	stream = true
	for name, call := range streams {
		t.Run("stream/"+name, func(t *testing.T) { check(t, call) })
	}
}
