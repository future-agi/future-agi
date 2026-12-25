package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

const pixel = "iVBORw0KGgo="

// A picture in a tool result and the mark of a failed tool reach the provider
// in its own form, whichever API the client speaks. A provider that takes text
// only in a tool result gets the picture in the user message after it, and the
// answer names a mark that a provider has no field for.
func TestToolResultsKeepTheirPicturesAndErrors(t *testing.T) {
	const (
		messages = `{"model":"MODEL","max_tokens":20,"messages":[{"role":"user","content":"look"},
			{"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"shot","input":{}},{"type":"tool_use","id":"call_2","name":"read","input":{}}]},
			{"role":"user","content":[
				{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"` + pixel + `"}}]},
				{"type":"tool_result","tool_use_id":"call_2","is_error":true,"content":"no such file"},
				{"type":"text","text":"and now?"}]}]}`
		genai = `{"contents":[{"role":"user","parts":[{"text":"look"}]},
			{"role":"model","parts":[{"functionCall":{"name":"shot","args":{}}},{"functionCall":{"name":"read","args":{}}}]},
			{"role":"user","parts":[
				{"functionResponse":{"name":"shot","response":{"output":"done"},"parts":[{"inlineData":{"mimeType":"image/png","data":"` + pixel + `"}}]}},
				{"functionResponse":{"name":"read","response":{"error":"no such file"}}}]}]}`
		chat = `{"model":"MODEL","messages":[{"role":"user","content":"look"},
			{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"shot","arguments":"{}"}}]},
			{"role":"tool","tool_call_id":"call_1","content":[{"type":"text","text":"done"},{"type":"image_url","image_url":{"url":"data:image/png;base64,` + pixel + `"}}]}]}`
		imageURL = `{"type":"image_url","image_url":{"url":"data:image/png;base64,` + pixel + `"}}`
		source   = `"source":{"type":"base64","media_type":"image/png","data":"` + pixel + `"}`
	)
	type provider struct {
		answer string
		new    func(config.ProviderConfig) (providers.Provider, error)
	}
	openai := provider{chatAnswer, func(c config.ProviderConfig) (providers.Provider, error) { return openaiprov.New("openai", c) }}
	claude := provider{messagesAnswer, func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }}
	google := provider{geminiAnswer, func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }}
	command := provider{cohereAnswer, func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }}
	amazon := func(answer string) provider {
		return provider{answer, func(c config.ProviderConfig) (providers.Provider, error) {
			c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
			return bedrock.New("bedrock", c)
		}}
	}
	microsoft := provider{chatAnswer, func(c config.ProviderConfig) (providers.Provider, error) { return azure.New("azure", c) }}
	const moved = `{"role":"tool","content":"done","tool_call_id":"call_1"},{"role":"tool","content":"no such file","tool_call_id":"call_2"},` +
		`{"role":"user","content":[{"text":"From the result of tool call call_1:","type":"text"},` + imageURL + `,{"text":"and now?","type":"text"}]}`
	for _, tc := range []struct {
		name, model string
		provider    provider
		path, body  string
		want        []string
		drops       string
	}{
		{"Messages to OpenAI", "other-model", openai, "/v1/messages", messages, []string{moved}, "is_error"},
		{"Messages to Azure", "other-model", microsoft, "/v1/messages", messages, []string{moved}, "is_error"},
		{"Messages to Gemini 3", "gemini-3.8-flash", google, "/v1/messages", messages, []string{
			`{"functionResponse":{"name":"shot","response":{"result":"done"},"parts":[{"inlineData":{"mimeType":"image/png","data":"` + pixel + `"}}]}}`,
			`{"functionResponse":{"name":"read","response":{"error":"no such file"}}}`}, ""},
		{"Messages to Gemini 2.5", "gemini-2.5-flash", google, "/v1/messages", messages, []string{
			`{"functionResponse":{"name":"shot","response":{"result":"done"}}},{"functionResponse":{"name":"read","response":{"error":"no such file"}}}]},` +
				`{"role":"user","parts":[{"text":"From the result of tool call call_1:"},{"inlineData":{"mimeType":"image/png","data":"` + pixel + `"}},{"text":"and now?"}]}`}, ""},
		{"Messages to Bedrock", "anthropic.claude-test-v1:0", amazon(messagesAnswer), "/v1/messages", messages, []string{
			`{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"},{"type":"image",` + source + `}]}`,
			`{"type":"tool_result","tool_use_id":"call_2","content":[{"type":"text","text":"no such file"}],"is_error":true}`}, ""},
		{"Messages to Bedrock Converse", "us.anthropic.claude-test-v1:0", amazon(converseAnswer), "/v1/messages", messages, []string{
			`{"toolResult":{"toolUseId":"call_1","content":[{"text":"done"},{"image":{"format":"png","source":{"bytes":"` + pixel + `"}}}]}}`,
			`{"toolResult":{"toolUseId":"call_2","content":[{"text":"no such file"}],"status":"error"}}`}, ""},
		{"Messages to another model on Converse", "us.meta.llama-test-v1:0", amazon(converseAnswer), "/v1/messages", messages, []string{
			`{"toolResult":{"toolUseId":"call_2","content":[{"text":"no such file"}]}}`}, "is_error"},
		{"Messages to Cohere", "command-a-vision-test", command, "/v1/messages", messages, []string{
			`{"role":"user","content":[{"type":"text","text":"From the result of tool call call_1:"},` + imageURL + `,{"type":"text","text":"and now?"}]}`}, "is_error"},
		{"GenAI to Claude", "claude-haiku-4-5", claude, "/v1beta/models/MODEL:generateContent", genai, []string{
			`"content":[{"type":"text","text":"{\"output\":\"done\"}"},{"type":"image",` + source + `}]}`,
			`"content":[{"type":"text","text":"{\"error\":\"no such file\"}"}],"is_error":true}`}, ""},
		{"GenAI to OpenAI", "gpt-4o", openai, "/v1beta/models/MODEL:generateContent", genai, []string{`{"image_url":{"url":"data:image/png;base64,` + pixel + `"},"type":"image_url"}]}]`}, "is_error"},
		{"chat to Claude", "claude-test", claude, "/v1/chat/completions", chat, []string{
			`{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"},{"type":"image",` + source + `}]}`}, ""},
		{"chat to Gemini 3", "gemini-3.8-flash", google, "/v1/chat/completions", chat, []string{`"parts":[{"inlineData":{"mimeType":"image/png","data":"` + pixel + `"}}]`}, ""},
		// These were answered before, without the picture. They still are where the
		// provider would refuse it, and the answer names it.
		{"Messages to a Cohere model for text", "command-r-test", command, "/v1/messages", messages, []string{`{"role":"user","content":"and now?"}`}, "is_error,image"},
		{"chat to a Cohere model for text", "command-r-test", command, "/v1/chat/completions", chat, []string{`{"role":"tool","content":"done","tool_call_id":"call_1"}`}, "image_unsupported"},
		{"GenAI to a model that nobody knows", "other-model", openai, "/v1beta/models/MODEL:generateContent", genai, []string{`{"role":"tool","content":"{\"output\":\"done\"}","name":"shot","tool_call_id"`}, "image_unsupported,is_error"},
		{"GenAI to another model on Converse", "us.meta.llama-test-v1:0", amazon(converseAnswer), "/v1beta/models/MODEL:generateContent", genai, []string{`"content":[{"text":"{\"output\":\"done\"}"}]`}, "image_unsupported,is_error"},
		{"chat to Claude, a picture type that it has not", "claude-test", claude, "/v1/chat/completions", strings.Replace(chat, "image/png", "image/tiff", 1), []string{`"content":[{"type":"text","text":"done"}]`}, "image_unsupported"},
		{"chat to Claude, a picture behind an address", "claude-test", claude, "/v1/chat/completions", strings.Replace(chat, "data:image/png;base64,"+pixel, "https://example.invalid/a.png", 1), []string{`"content":[{"type":"text","text":"done"}]`}, "image_unsupported"},
		{"chat to Gemini, a picture type that it has not", "gemini-2.5-flash", google, "/v1/chat/completions", strings.Replace(chat, "image/png", "image/gif", 1), []string{`"response":{"result":"done"}}}]`}, "image_unsupported"},
		{"chat to OpenAI is sent as it is", "other-model", openai, "/v1/chat/completions", chat, []string{
			`{"role":"tool","content":[{"type":"text","text":"done"},` + imageURL + `],"tool_call_id":"call_1"}]`}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent string
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = string(body)
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, tc.provider.answer)
			}))
			t.Cleanup(upstream.Close)
			p, err := tc.provider.new(config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider("tool-results", p, []string{tc.model})
			path, body := strings.Replace(tc.path, "MODEL", tc.model, 1), strings.Replace(tc.body, "MODEL", tc.model, 1)
			if strings.HasPrefix(tc.model, "gemini-3") {
				body = strings.ReplaceAll(body, "call_1", "call_1::sig::c2ln") // Gemini 3 wants its signature back
			}
			for _, status := range []string{"miss", "hit_exact"} {
				w := postCachedBridge(t, srv, path, body)
				for _, want := range tc.want {
					if !strings.Contains(sent, want) {
						t.Errorf("sent %s\nwant %s", sent, want)
					}
				}
				if strings.Contains(tc.drops, "image") && (strings.Contains(sent, pixel) || strings.Contains(sent, "example.invalid")) {
					t.Errorf("sent the picture that it names: %s", sent)
				}
				if strings.Contains(sent, `"is_error"`) != (strings.Contains(strings.Join(tc.want, ""), `"is_error"`)) {
					t.Errorf("is_error in %s", sent)
				}
				if got := w.Header().Get("x-agentcc-translation-drops"); got != tc.drops {
					t.Errorf("%s: named %q, want %q", w.Header().Get("x-agentcc-cache"), got, tc.drops)
				}
				if got := w.Header().Get("x-agentcc-cache"); got != status {
					t.Errorf("cache %q, want %q", got, status)
				}
			}
		})
	}
}

// Over the Responses API a function call output holds the picture itself.
func TestToolResultPictureOverResponses(t *testing.T) {
	srv, upstream := newResponsesBridgeServer(t)
	w := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(`{"model":"gpt-5.6-terra","max_tokens":20,
		"tools":[{"name":"shot","input_schema":{"type":"object"}}],"messages":[{"role":"user","content":"look"},
		{"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"shot","input":{}}]},
		{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"`+pixel+`"}}]}]}]}`))
	req.Header.Set("Content-Type", "application/json")
	srv.httpServer.Handler.ServeHTTP(w, req)
	const want = `"output":[{"type":"input_text","text":"done"},{"type":"input_image","image_url":"data:image/png;base64,` + pixel + `","detail":"auto"}]`
	if sent := string(upstream.body("/v1/responses")); w.Code != http.StatusOK || !strings.Contains(sent, want) {
		t.Fatalf("status %d: %s\nsent %s\nwant %s", w.Code, w.Body, sent, want)
	}
}

// A provider that takes neither a picture in a tool result nor the mark of a failed
// tool, whatever its pages say, answers all the same: the second call of the attempt
// is what the gateway sent before, and the answer names what is missing in it.
func TestARefusedPictureDoesNotFailTheRequest(t *testing.T) {
	const (
		contents = `{"contents":[{"role":"user","parts":[{"text":"look"}]},
			{"role":"model","parts":[{"functionCall":{"name":"shot","args":{}}},{"functionCall":{"name":"read","args":{}}}]},
			{"role":"user","parts":[
				{"functionResponse":{"name":"shot","response":{"output":"done"},"parts":[{"inlineData":{"mimeType":"image/png","data":"` + pixel + `"}}]}},
				{"functionResponse":{"name":"read","response":{"error":"no such file"}}}]}]}`
		chat = `{"model":"MODEL","stream":STREAM,"messages":[{"role":"user","content":"look"},
			{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"shot","arguments":"{}"}},{"id":"call_2","type":"function","function":{"name":"read","arguments":"{}"}}]},
			{"role":"tool","tool_call_id":"call_1","content":[{"type":"text","text":"done"},{"type":"image_url","image_url":{"url":"data:image/png;base64,` + pixel + `"}}]},
			{"role":"tool","tool_call_id":"call_2","is_error":true,"content":"no such file"}]}`
		user = `{"model":"MODEL","stream":STREAM,"messages":[{"role":"user","content":[{"type":"text","text":"look"},{"type":"image_url","image_url":{"url":"data:image/png;base64,` + pixel + `"}}]}]}`
		// A Messages client's picture was refused by the gateway itself. Its mark was lost.
		messages = `{"model":"MODEL","stream":STREAM,"max_tokens":20,"messages":[{"role":"user","content":"look"},
			{"role":"assistant","content":[{"type":"tool_use","id":"call_2","name":"read","input":{}}]},
			{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_2","is_error":true,"content":"no such file"}]}]}`
		whole, stream, completions = "/v1beta/models/MODEL:generateContent", "/v1beta/models/MODEL:streamGenerateContent?alt=sse", "/v1/chat/completions"
		// What Claude was sent for the two tool results.
		claudeBefore = `{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"}]}`
	)
	openai := func(c config.ProviderConfig) (providers.Provider, error) { return openaiprov.New("openai", c) }
	claude := func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }
	google := func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }
	command := func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }
	amazon := func(c config.ProviderConfig) (providers.Provider, error) {
		c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
		return bedrock.New("bedrock", c)
	}
	for _, tc := range []struct {
		name, model    string
		open           func(config.ProviderConfig) (providers.Provider, error)
		answer, stream string
		path, body     string
		before, drops  string
	}{
		{"chat to Claude", "claude-haiku-4-5", claude, messagesAnswer, claudeStream, completions, chat, claudeBefore, "is_error_unsupported,image_unsupported"},
		{"chat to Claude on Bedrock", "anthropic.claude-haiku-4-5-20251001-v1:0", amazon, messagesAnswer, "", completions, chat, claudeBefore, "is_error_unsupported,image_unsupported"},
		{"chat to Claude under a name of its own", "prod.claude-haiku-4-5", amazon, messagesAnswer, "", completions, chat, claudeBefore, "is_error_unsupported,image_unsupported"},
		{"chat to Gemini", "gemini-2.5-flash", google, geminiAnswer, geminiStream, completions, chat, `"response":{"result":"no such file"}`, "is_error_unsupported,image_unsupported"},
		{"chat to Cohere", "command-a-vision-07-2025", command, cohereAnswer, "", completions, user, `"content":"look"`, "image_unsupported"},
		{"GenAI to OpenAI", "gpt-4o", openai, chatAnswer, chatStream, whole, contents, `{"role":"tool","content":"{\"output\":\"done\"}","name":"shot","tool_call_id"`, "image_unsupported,is_error"},
		{"GenAI to Claude", "claude-haiku-4-5", claude, messagesAnswer, claudeStream, whole, contents, `"content":[{"type":"text","text":"{\"error\":\"no such file\"}"}]}`, "image_unsupported,is_error"},
		{"GenAI to Converse", "us.anthropic.claude-haiku-4-5-20251001-v1:0", amazon, converseAnswer, "", whole, contents, `"content":[{"text":"{\"output\":\"done\"}"}]}}`, "image_unsupported,is_error"},
		{"Messages to Converse", "us.anthropic.claude-haiku-4-5-20251001-v1:0", amazon, converseAnswer, "", "/v1/messages", messages, `"content":[{"text":"no such file"}]}}`, "is_error"},
	} {
		for _, streamed := range []bool{false, true} {
			if streamed && tc.stream == "" {
				continue
			}
			t.Run(tc.name+", stream "+strconv.FormatBool(streamed), func(t *testing.T) {
				upstream := newRefusing(t, tc.answer, tc.stream, func(body string) bool {
					return strings.Contains(body, pixel) || strings.Contains(body, `"is_error"`) || strings.Contains(body, `"status":"error"`) || strings.Contains(body, `"response":{"error"`)
				})
				p, err := tc.open(config.ProviderConfig{BaseURL: upstream.server.URL, APIKey: "test-key"})
				if err != nil {
					t.Fatal(err)
				}
				srv, _ := newCachedResponsesBridgeServer(t)
				srv.registry.RegisterProvider(p.ID(), p, []string{tc.model})
				path := tc.path
				if streamed && path == whole {
					path = stream
				}
				path = strings.Replace(path, "MODEL", tc.model, 1)
				body := strings.NewReplacer("MODEL", tc.model, "STREAM", strconv.FormatBool(streamed)).Replace(tc.body)
				w := askBridge(srv, path, body)
				sent := upstream.sent()
				if w.Code != http.StatusOK || len(sent) != 2 || !strings.Contains(sent[1], tc.before) {
					t.Fatalf("status %d after %d calls: %s\n%s\nwant in the second %s", w.Code, len(sent), w.Body, sent, tc.before)
				}
				if got := w.Header().Get("x-agentcc-translation-drops"); got != tc.drops {
					t.Errorf("named %q, want %q", got, tc.drops)
				}
				if !streamed {
					hit := postCachedBridge(t, srv, path, body)
					if hit.Header().Get("x-agentcc-cache") != "hit_exact" || hit.Header().Get("x-agentcc-translation-drops") != tc.drops {
						t.Errorf("the cached answer names %q, the first one %q", hit.Header().Get("x-agentcc-translation-drops"), tc.drops)
					}
				}
			})
		}
	}
}
