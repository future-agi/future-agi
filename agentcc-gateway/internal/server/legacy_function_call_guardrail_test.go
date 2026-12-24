package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The guardrails hold for a function call in the legacy
// function_call as they do for one in tool_calls: in the request's history, in
// a plain answer and in a stream, which is held until the check has read it.

const legacyForbidden = "delete_all"

// answerCallForms are the ways a provider's answer can call delete_all; an
// answer with both forms calls lookup in the other one.
var answerCallForms = []struct{ name, message, delta string }{
	{"tool_calls",
		`"tool_calls":[{"id":"c1","type":"function","function":{"name":"delete_all","arguments":"{}"}}]`,
		`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"delete_all","arguments":"{}"}}]`},
	{"function_call",
		`"function_call":{"name":"delete_all","arguments":"{}"}`,
		`"function_call":{"name":"delete_all","arguments":"{}"}`},
	{"both, in tool_calls",
		`"tool_calls":[{"id":"c1","type":"function","function":{"name":"delete_all","arguments":"{}"}}],"function_call":{"name":"lookup","arguments":"{}"}`,
		`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"delete_all","arguments":"{}"}}],"function_call":{"name":"lookup","arguments":"{}"}`},
	{"both, in function_call",
		`"tool_calls":[{"id":"c1","type":"function","function":{"name":"lookup","arguments":"{}"}}],"function_call":{"name":"delete_all","arguments":"{}"}`,
		`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":"{}"}}],"function_call":{"name":"delete_all","arguments":"{}"}`},
}

// callingUpstream answers a chat request with message, or streams delta.
func callingUpstream(message, delta, finish string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		body, _ := io.ReadAll(r.Body)
		var req struct {
			Stream bool `json:"stream"`
		}
		_ = json.Unmarshal(body, &req)
		if !req.Stream {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":null,%s},"finish_reason":%q}],"usage":{"prompt_tokens":5,"completion_tokens":9,"total_tokens":14}}`, message, finish)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, choice := range []string{`{"index":0,"delta":{"role":"assistant","content":null}}`, `{"index":0,"delta":{` + delta + `}}`, fmt.Sprintf(`{"index":0,"delta":{},"finish_reason":%q}`, finish)} {
			fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1760000000,\"model\":\"gpt-4o\",\"choices\":[%s]}\n\n", choice)
		}
		fmt.Fprint(w, "data: [DONE]\n\n")
	}
}

// answerToolRule is a Tool Permissions rule in the config file, at the post
// stage, that blocks an answer that calls delete_all.
func answerToolRule(upstream http.HandlerFunc) postBlockSetup {
	return postBlockSetup{upstream: upstream, staticRule: toolPermissions, checks: map[string]guardrails.Guardrail{
		toolPermissions: toolperm.New(toolPermissions, map[string]any{"mode": "denylist", "apply_to": "response", "tools": legacyForbidden})}}
}

func TestAnswerCheck_AForbiddenCallIsWithheldInEitherForm(t *testing.T) {
	for _, form := range answerCallForms {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream %t", form.name, stream), func(t *testing.T) {
				g := newPostBlockGateway(t, answerToolRule(callingUpstream(form.message, form.delta, "function_call")))
				code, body := g.do(t, "/v1/chat/completions", answerChatBody(stream))
				if strings.Contains(body, `"arguments"`) {
					t.Errorf("the client got the call: %s", body)
				}
				if !strings.Contains(body, "content_blocked") {
					t.Errorf("status %d, body %s; want the guardrail's content_blocked", code, body)
				}
				assertBlockLogged(t, g.entry(t), toolPermissions)
			})
		}
	}
}

func TestAnswerCheck_AnAllowedLegacyCallIsServed(t *testing.T) {
	const call = `"function_call":{"name":"lookup","arguments":"{\"id\":7}"}`
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %t", stream), func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(callingUpstream(call, call, "function_call")))
			code, body := g.do(t, "/v1/chat/completions", answerChatBody(stream))
			if code != http.StatusOK || !strings.Contains(body, call) || !strings.Contains(body, `"finish_reason":"function_call"`) {
				t.Errorf("status %d, body %s; want the call as the provider sent it", code, body)
			}
		})
	}
}

func legacyHistory(arguments string) string {
	args, _ := json.Marshal(arguments)
	return `{"model":"gpt-4o","messages":[{"role":"user","content":"Look my record up."},` +
		`{"role":"assistant","content":null,"function_call":{"name":"lookup","arguments":` + string(args) + `}},` +
		`{"role":"function","name":"lookup","content":"found"}]}`
}

func TestRequestCheck_LegacyFunctionCallArguments(t *testing.T) {
	for _, shape := range requestCheckShapes {
		t.Run("a match is refused / "+shape.name, func(t *testing.T) {
			g, calls := newRequestCheckGateway(t, shape.setup)
			code, body := g.do(t, "/v1/chat/completions", legacyHistory(toolCallArgs))
			assertRequestRefused(t, g, calls, openaiWire, code, body, requestCheck)
		})
		t.Run("no match is sent / "+shape.name, func(t *testing.T) {
			g, calls := newRequestCheckGateway(t, shape.setup)
			code, body := g.do(t, "/v1/chat/completions", legacyHistory(`{"id":"r-7"}`))
			if code != http.StatusOK || calls.count() != 1 || !strings.Contains(calls.bodies[0], `"function_call":{"name":"lookup","arguments":"{\"id\":\"r-7\"}"}`) {
				t.Errorf("status %d, body %s, the provider got %v; want the history as sent", code, body, calls.bodies)
			}
		})
	}
	for _, shape := range remediationShapes("mask") {
		t.Run("a rewrite reaches the provider and the log / "+shape.name, func(t *testing.T) {
			setup := shape.setup
			setup.capture = true
			g, calls := newRequestCheckGateway(t, setup)
			code, resp := g.do(t, "/v1/chat/completions", legacyHistory(toolCallArgs))
			const masked = `{\"ssn\":\"***\",\"note\":\"file it\"}`
			if sent := assertRewriteSent(t, calls, code, resp, "***", 1); !strings.Contains(sent, masked) {
				t.Errorf("the provider got %s, want the arguments masked in place", sent)
			}
			logged, _ := json.Marshal(g.entry(t)["request_body"])
			if strings.Contains(string(logged), requestCheckSSN) || !strings.Contains(string(logged), masked) {
				t.Errorf("the log keeps %s, want the arguments masked", logged)
			}
		})
	}
}

func TestRequestCheck_LegacyFunctionsAreHeldToTheToolRules(t *testing.T) {
	for _, tc := range []struct {
		name, functions string
		allowed         bool
	}{
		{"allowed", `[{"name":"lookup"}]`, true},
		{"not allowed", `[{"name":"lookup"},{"name":"delete_all"}]`, false},
		{"unreadable", `[{"description":"no name"}]`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g, calls := newRequestCheckGateway(t, toolPermissionsSetup())
			code, body := g.do(t, "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}],"functions":`+tc.functions+`}`)
			if tc.allowed {
				if code != http.StatusOK || calls.count() != 1 {
					t.Errorf("status %d, body %s; want the request sent", code, body)
				}
				return
			}
			assertRequestRefused(t, g, calls, openaiWire, code, body, toolPermissions)
		})
	}
}

func legacyChunk(name, arguments, finish string) models.StreamChunk {
	choice := models.StreamChoice{Delta: models.Delta{FunctionCall: &models.FunctionCallDelta{Name: name, Arguments: arguments}}}
	if finish != "" {
		choice.FinishReason = &finish
	}
	return models.StreamChunk{Choices: []models.StreamChoice{choice}}
}

func TestStreamCaptureAssemblesTheLegacyFunctionCall(t *testing.T) {
	for _, tc := range []struct {
		name     string
		chunks   []models.StreamChunk
		want     *models.FunctionCall
		complete bool
	}{
		{"whole", []models.StreamChunk{legacyChunk("weather", "", ""), legacyChunk("", `{"city":`, ""), legacyChunk("", `"Paris"}`, ""), chunk("", "function_call")},
			&models.FunctionCall{Name: "weather", Arguments: `{"city":"Paris"}`}, true},
		{"finished with stop", []models.StreamChunk{legacyChunk("weather", "{}", ""), chunk("", "stop")}, &models.FunctionCall{Name: "weather", Arguments: "{}"}, true},
		{"cut off", []models.StreamChunk{legacyChunk("weather", `{"city":`, "")}, &models.FunctionCall{Name: "weather", Arguments: `{"city":`}, false},
		{"over the token limit", []models.StreamChunk{legacyChunk("weather", `{"city":`, ""), chunk("", "length")}, &models.FunctionCall{Name: "weather", Arguments: `{"city":`}, false},
		{"without a name", []models.StreamChunk{legacyChunk("", "{}", ""), chunk("", "function_call")}, &models.FunctionCall{Arguments: "{}"}, false},
		{"an empty call beside text", []models.StreamChunk{chunk("hi", ""), legacyChunk("", "", ""), chunk("", "stop")}, nil, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := newStreamCapture(true)
			for _, ch := range tc.chunks {
				c.observe(ch)
			}
			resp := &models.ChatCompletionResponse{}
			c.applyTo(resp)
			if len(resp.Choices) != 1 {
				t.Fatalf("captured %+v", resp.Choices)
			}
			got := resp.Choices[0].Message.FunctionCall
			if (got == nil) != (tc.want == nil) || (got != nil && *got != *tc.want) {
				t.Errorf("captured %+v, want %+v", got, tc.want)
			}
			if c.complete() != tc.complete {
				t.Errorf("complete() = %v, want %v", c.complete(), tc.complete)
			}
		})
	}
}

func TestALegacyFunctionCallIsOutputInAStream(t *testing.T) {
	if !chunkCarriesOutput(legacyChunk("weather", "", "")) {
		t.Error("a function call's name did not start the time to first token")
	}
	if chunkCarriesOutput(legacyChunk("", "", "")) {
		t.Error("an empty function call started the time to first token")
	}
	var output streamedOutput
	output.observe(legacyChunk("weather", `{"a":1}`, ""))
	if output.chars != len(`weather{"a":1}`) {
		t.Errorf("counted %d characters of output, want the name and the arguments", output.chars)
	}
}

func TestCompleteTextMessageIsNotAFunctionCall(t *testing.T) {
	m := models.Message{Role: "assistant", Content: json.RawMessage(`"hi"`)}
	if !completeTextMessage(m) {
		t.Fatal("a text message is not complete text")
	}
	m.FunctionCall = &models.FunctionCall{Name: "weather", Arguments: "{}"}
	if completeTextMessage(m) {
		t.Error("a message with a function call was called complete text")
	}
}

// A managed stream whose first output is a legacy function call starts as a
// normal stream and bills the reported usage.
func TestManagedStreamStartsWithALegacyFunctionCall(t *testing.T) {
	g := newManagedTestGateway(t, managedOptIn())
	installBillabilityModels(billabilityModels(t))(t, g)
	g.ledger.SetMicros("org-m", 1_000_000)
	up := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
		w.Header().Set("Content-Type", "text/event-stream")
		writeManagedChunk(w, model, `"choices":[{"index":0,"delta":{"role":"assistant","content":null,"function_call":{"name":"lookup","arguments":""}}}]`)
		writeManagedChunk(w, model, `"choices":[{"index":0,"delta":{"function_call":{"arguments":"{}"}}}]`)
		writeManagedChunk(w, model, `"choices":[{"index":0,"delta":{},"finish_reason":"function_call"}],"usage":{"prompt_tokens":8,"completion_tokens":3}`)
		fmt.Fprint(w, "data: [DONE]\n\n")
	})
	g.managed.streamWith.Store(&up)
	status, body, complete := sendManagedWithin(t, g, "/v1/chat/completions", "acme/token", 10*time.Second)
	spent, held := settledAccount(t, g)
	if !complete || status != http.StatusOK || spent != 48 || held != 0 || !strings.Contains(body, `"function_call":{"name":"lookup"`) {
		t.Errorf("complete=%t status=%d spent=%d held=%d body=%.400s", complete, status, spent, held, body)
	}
}
