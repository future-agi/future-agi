package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The GPT-6 models take function tools on OpenAI's chat completions never, or only
// with reasoning off. A chat request with tools reaches the Responses API on every
// way into the gateway, and its answer comes back in the caller's own shape.
func TestGPT6ToolsOnEveryWayIn(t *testing.T) {
	post := func(path, body string, headers map[string]string) func(*testing.T, *Server) string {
		return func(t *testing.T, srv *Server) string {
			t.Helper()
			req := httptest.NewRequest(http.MethodPost, path, bytes.NewBufferString(body))
			req.Header.Set("Content-Type", "application/json")
			for k, v := range headers {
				req.Header.Set(k, v)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			return w.Body.String()
		}
	}
	genAI := `{"contents":[{"role":"user","parts":[{"text":"Weather in Paris?"}]}],
		"tools":[{"functionDeclarations":[{"name":"get_weather","description":"Weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}]}]}`
	ways := map[string]func(model string) func(*testing.T, *Server) string{
		"chat": func(m string) func(*testing.T, *Server) string {
			return post("/v1/chat/completions", chatToolBody(m, false, ""), nil)
		},
		"chat stream": func(m string) func(*testing.T, *Server) string {
			return post("/v1/chat/completions", chatToolBody(m, true, ""), nil)
		},
		"messages": func(m string) func(*testing.T, *Server) string {
			return func(t *testing.T, srv *Server) string { return postToolMessage(t, srv, m, false).Body.String() }
		},
		"messages stream": func(m string) func(*testing.T, *Server) string {
			return func(t *testing.T, srv *Server) string { return postToolMessage(t, srv, m, true).Body.String() }
		},
		"genai": func(m string) func(*testing.T, *Server) string {
			return post("/v1beta/models/"+m+":generateContent", genAI, nil)
		},
		"genai stream": func(m string) func(*testing.T, *Server) string {
			return post("/v1beta/models/"+m+":streamGenerateContent?alt=sse", genAI, nil)
		},
		"batch": func(m string) func(*testing.T, *Server) string {
			return func(t *testing.T, srv *Server) string {
				t.Helper()
				var req models.ChatCompletionRequest
				if err := json.Unmarshal([]byte(chatToolBody(m, false, "")), &req); err != nil {
					t.Fatal(err)
				}
				b := srv.batchProcessor.Submit([]*models.ChatCompletionRequest{&req}, 1)
				for deadline := time.Now().Add(10 * time.Second); b.GetStatus() == "processing" && time.Now().Before(deadline); {
					time.Sleep(10 * time.Millisecond)
				}
				results := resultsOf(t, b)
				if len(results) != 1 || !strings.Contains(results[0], `"status":"success"`) {
					t.Fatalf("batch %q: %s", b.GetStatus(), results)
				}
				var result struct {
					Response json.RawMessage `json:"response"`
				}
				if err := json.Unmarshal([]byte(results[0]), &result); err != nil {
					t.Fatal(err)
				}
				return string(result.Response)
			}
		},
	}
	for _, model := range gpt6Models {
		for way, call := range ways {
			t.Run(model+"/"+way, func(t *testing.T) {
				srv, upstream := newResponsesBridgeServer(t)
				answer := call(model)(t, srv)
				checkHits(t, upstream, 0, 1)
				if !strings.Contains(answer, "get_weather") || !strings.Contains(answer, "Paris") || strings.Contains(answer, `"error"`) {
					t.Errorf("answer without the tool call: %s", answer)
				}
				var sent struct {
					Model string `json:"model"`
				}
				if err := json.Unmarshal(upstream.body("/v1/responses"), &sent); err != nil || sent.Model != model {
					t.Errorf("/v1/responses got the model %q (%v)", sent.Model, err)
				}
			})
		}
	}
}

// Where a request with tools goes for each effort, and what the caller gets.
func TestToolsWithAReasoningEffortReachAnEndpointThatTakesThem(t *testing.T) {
	const chat, responses = "/v1/chat/completions", "/v1/responses"
	for _, tc := range []struct {
		model, effort, path string
		status              int
	}{
		{"gpt-6-sol", "none", chat, 200},
		{"gpt-6-sol", "low", responses, 200},
		{"gpt-6-luna", "none", chat, 200},
		{"gpt-6-luna", "high", responses, 200},
		{"gpt-6.1-terra", "none", responses, 200},
		{"gpt-6.1-terra", "medium", responses, 200},
		{"gpt-6.3-astra", "max", responses, 200},
		// The model has no such effort: OpenAI's own answer reaches the caller.
		{"gpt-6.2-sol", "none", responses, 400},
		{"gpt-5.5", "", chat, 200},
		{"gpt-5.5", "none", chat, 200},
		{"gpt-5.5", "high", responses, 200},
		{"gpt-5.4", "", chat, 200},
		{"gpt-5.4", "low", responses, 200},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/%s/stream=%t", tc.model, tc.effort, stream), func(t *testing.T) {
				srv, upstream := newResponsesBridgeServer(t)
				extra := ""
				if tc.effort != "" {
					extra = fmt.Sprintf(`"reasoning_effort":%q,`, tc.effort)
				}
				w := postBridgeChat(t, srv, chatToolBody(tc.model, stream, extra), nil)
				if w.Code != tc.status {
					t.Fatalf("status = %d, want %d. Body: %s", w.Code, tc.status, w.Body.String())
				}
				if tc.status != 200 && !strings.Contains(w.Body.String(), "does not support 'none' with this model") {
					t.Errorf("body = %s, want the reason", w.Body.String())
				}
				if upstream.count(tc.path) != 1 || upstream.count(chat)+upstream.count(responses) != 1 {
					t.Errorf("hits = %v, want one on %s", upstream.hits, tc.path)
				}
				var sent struct {
					Effort    string `json:"reasoning_effort"`
					Reasoning struct {
						Effort string `json:"effort"`
					} `json:"reasoning"`
				}
				if err := json.Unmarshal(upstream.body(tc.path), &sent); err != nil {
					t.Fatal(err)
				}
				if sent.Effort+sent.Reasoning.Effort != tc.effort {
					t.Errorf("the effort sent is %q, want %q", sent.Effort+sent.Reasoning.Effort, tc.effort)
				}
			})
		}
	}
}

// Everything a tool conversation carries goes over: strict tools, the choice of a
// tool, parallel calls and their results, an image, and an output format.
func TestGPT6ToolConversationOverResponses(t *testing.T) {
	const body = `{"model":"gpt-6.2-sol","reasoning_effort":"low","parallel_tool_calls":%t,"tool_choice":%s,
		"tools":[{"type":"function","function":{"name":"get_weather","strict":true,"parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"],"additionalProperties":false}}}],
		"response_format":{"type":"json_schema","json_schema":{"name":"answer","strict":true,"schema":{"type":"object"}}},
		"messages":[
			{"role":"user","content":[{"type":"text","text":"Weather here?"},{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]},
			{"role":"assistant","content":null,"tool_calls":[
				{"id":"call_a","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Paris\"}"}},
				{"id":"call_b","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Rome\"}"}}]},
			{"role":"tool","tool_call_id":"call_a","content":"sun"},
			{"role":"tool","tool_call_id":"call_b","content":"rain"}]}`
	const input = `[{"type":"message","role":"user","content":[{"type":"input_text","text":"Weather here?"},{"type":"input_image","image_url":"data:image/png;base64,AAAA","detail":"auto"}]},` +
		`{"type":"function_call","call_id":"call_a","name":"get_weather","arguments":"{\"city\":\"Paris\"}"},` +
		`{"type":"function_call","call_id":"call_b","name":"get_weather","arguments":"{\"city\":\"Rome\"}"},` +
		`{"type":"function_call_output","call_id":"call_a","output":"sun"},` +
		`{"type":"function_call_output","call_id":"call_b","output":"rain"}]`
	for choice, want := range map[string]string{
		`"auto"`:     `"auto"`,
		`"none"`:     `"none"`,
		`"required"`: `"required"`,
		`{"type":"function","function":{"name":"get_weather"}}`: `{"type":"function","name":"get_weather"}`,
	} {
		for _, parallel := range []bool{true, false} {
			srv, upstream := newResponsesBridgeServer(t)
			w := postBridgeChat(t, srv, fmt.Sprintf(body, parallel, choice), nil)
			if w.Code != http.StatusOK {
				t.Fatalf("tool_choice %s: status = %d. Body: %s", choice, w.Code, w.Body.String())
			}
			checkHits(t, upstream, 0, 1)
			var sent struct {
				Input     json.RawMessage `json:"input"`
				Choice    json.RawMessage `json:"tool_choice"`
				Parallel  *bool           `json:"parallel_tool_calls"`
				Reasoning struct {
					Effort string `json:"effort"`
				} `json:"reasoning"`
				Tools []struct {
					Strict bool `json:"strict"`
				} `json:"tools"`
				Text struct {
					Format struct {
						Name string `json:"name"`
					} `json:"format"`
				} `json:"text"`
			}
			if err := json.Unmarshal(upstream.body("/v1/responses"), &sent); err != nil {
				t.Fatal(err)
			}
			if string(sent.Input) != input {
				t.Errorf("input = %s\nwant    %s", sent.Input, input)
			}
			if string(sent.Choice) != want || sent.Parallel == nil || *sent.Parallel != parallel {
				t.Errorf("tool_choice %s, parallel_tool_calls %v; want %s, %v", sent.Choice, sent.Parallel, want, parallel)
			}
			if len(sent.Tools) != 1 || !sent.Tools[0].Strict || sent.Reasoning.Effort != "low" || sent.Text.Format.Name != "answer" {
				t.Errorf("sent %s, want the strict tool, the effort low and the format answer", upstream.body("/v1/responses"))
			}
		}
	}
}

// Two calls in one answer keep their order, names and ids.
func TestGPT6ParallelCallsOverResponses(t *testing.T) {
	srv, upstream := newResponsesBridgeServer(t)
	upstream.twoCalls = true
	w := postBridgeChat(t, srv, chatToolBody("gpt-6.3-astra", false, ""), nil)
	var whole chatToolCompletion
	if err := json.Unmarshal(w.Body.Bytes(), &whole); err != nil || len(whole.Choices) != 1 {
		t.Fatalf("%v: %s", err, w.Body.String())
	}
	var calls []string
	for _, c := range whole.Choices[0].Message.ToolCalls {
		calls = append(calls, c.ID+c.Function.Arguments)
	}
	want := `call_2{"city":"Paris"} call_3{"city":"Rome"}`
	if got := strings.Join(calls, " "); got != want {
		t.Errorf("calls = %s, want %s", got, want)
	}

	w = postBridgeChat(t, srv, chatToolBody("gpt-6.3-astra", true, ""), nil)
	streamed := map[int]string{}
	for _, line := range strings.Split(w.Body.String(), "\n") {
		var chunk struct {
			Choices []struct {
				Delta struct {
					ToolCalls []struct {
						Index    int    `json:"index"`
						ID       string `json:"id"`
						Function struct {
							Arguments string `json:"arguments"`
						} `json:"function"`
					} `json:"tool_calls"`
				} `json:"delta"`
			} `json:"choices"`
		}
		if data, ok := strings.CutPrefix(line, "data: {"); ok && json.Unmarshal([]byte("{"+data), &chunk) == nil {
			for _, choice := range chunk.Choices {
				for _, c := range choice.Delta.ToolCalls {
					streamed[c.Index] += c.ID + c.Function.Arguments
				}
			}
		}
	}
	if got := streamed[0] + " " + streamed[1]; got != want || len(streamed) != 2 {
		t.Errorf("streamed calls = %v, want %s", streamed, want)
	}
	checkHits(t, upstream, 0, 2)
}

// The endpoint is chosen again for the model that a fallback goes to.
func TestFallbackToGPT6TakesToolsOverResponses(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			srv, upstream := newResponsesBridgeServerWith(t, bridgeServerOptions{configure: func(cfg *config.Config) {
				cfg.Routing.DefaultStrategy = "least-latency"
				cfg.Routing.ModelFallbacks = map[string][]string{"gpt-5.5": {"gpt-6.2-sol"}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusBadGateway}}
			}})
			upstream.failChatModel = "gpt-5.5"
			w := postBridgeChat(t, srv, chatToolBody("gpt-5.5", stream, ""), nil)
			if stream {
				checkToolStream(t, w)
			} else {
				if w.Code != http.StatusOK {
					t.Fatalf("status = %d. Body: %s", w.Code, w.Body.String())
				}
				checkToolCompletion(t, w.Body.Bytes())
			}
			if upstream.count("/v1/responses") != 1 {
				t.Errorf("hits = %v, want the fallback on /v1/responses", upstream.hits)
			}
		})
	}
}

// A call that moved costs and logs what its tokens cost at the model's own price.
func TestGPT6ToolsOverResponsesCostAndLog(t *testing.T) {
	db := testModelDBPtr().Load()
	for _, model := range []string{"gpt-6-sol", "gpt-6.1-terra", "gpt-6.2-sol"} {
		info, ok := db.Get(model)
		if !ok {
			t.Fatalf("no price for %s", model)
		}
		want := 120*info.Pricing.InputPerToken + 40*info.Pricing.OutputPerToken
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", model, stream), func(t *testing.T) {
				seen, row, upstream := pricedBridgeCall(t, chatToolBody(model, stream, ""), stream)
				checkHits(t, upstream, 0, 1)
				if want == 0 || seen != fmt.Sprintf("%.6f", want) || math.Abs(row.Cost-want) > 1e-9 {
					t.Errorf("cost %s, logged %v; want %.6f", seen, row.Cost, want)
				}
				row.Cost = 0
				if row != (loggedRow{Model: model, PromptTokens: 120, CompletionTokens: 40, TotalTokens: 160, StatusCode: http.StatusOK, IsStream: stream}) {
					t.Errorf("logged %+v", row)
				}
			})
		}
	}
}
