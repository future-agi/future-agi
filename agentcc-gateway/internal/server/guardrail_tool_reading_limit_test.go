package server

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"
	"unsafe"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const nearMiss = "password: x secret= "

type lockedLog struct {
	sync.Mutex
	bytes.Buffer
}

func (l *lockedLog) Write(p []byte) (int, error) {
	l.Lock()
	defer l.Unlock()
	return l.Buffer.Write(p)
}

func (l *lockedLog) take() string {
	l.Lock()
	defer l.Unlock()
	defer l.Reset()
	return l.String()
}

// secretLimitGateway runs secret-detection with a time limit.
func secretLimitGateway(t *testing.T, where, action string, cfg map[string]any, limit time.Duration, failOpen bool, check ...guardrails.Guardrail) *rf17Gateway {
	const name = "secret-detection"
	s := postBlockSetup{failOpen: failOpen, checkTimeout: limit, checks: map[string]guardrails.Guardrail{name: append(check, secrets.New(cfg))[0]}}
	switch where {
	case "rule":
		s.requestRule, s.requestAction, s.requestConfig = name, action, cfg
	case "organization":
		s.orgRequestCheck, s.requestAction, s.requestConfig = name, action, cfg
	default:
		s.keyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"cfg_1"},
			Checks: map[string]*tenant.GuardrailCheck{name: {Enabled: true, Action: action, ConfidenceThreshold: 0.5, Config: cfg}}}}
	}
	g := newRF17Gateway(t, s)
	g.clientLimit = time.Minute
	return g
}

// slowSecrets is secret-detection with one more pattern of the given number of
// parts. Each part takes more than a second for 60 KB of the letter z on any
// machine, and more than 50 ms for 4 KB.
func slowSecrets(parts int) *secrets.SecretsGuardrail {
	g := secrets.New(nil)
	writable := func(field reflect.Value) reflect.Value {
		return reflect.NewAt(field.Type(), unsafe.Pointer(field.UnsafeAddr())).Elem()
	}
	detectors := writable(reflect.ValueOf(g).Elem().FieldByName("detectors"))
	slow := reflect.New(detectors.Type().Elem()).Elem()
	writable(slow.FieldByName("secretType")).SetString("slow")
	writable(slow.FieldByName("pattern")).Set(reflect.ValueOf(regexp.MustCompile(strings.Repeat(`(?:z?){1000}`, parts) + "#")))
	writable(slow.FieldByName("needs")).Set(reflect.ValueOf([]string{"zz"}))
	detectors.Set(reflect.Append(detectors, slow))
	return g
}

// toolBody is a request with text in its message and a tool for each
// description.
func toolBody(route, text string, descriptions ...string) (path, body string) {
	var tools []string
	for i, d := range descriptions {
		if route == "messages" {
			tools = append(tools, fmt.Sprintf(`{"name":"f%d","description":"%s","input_schema":{"type":"object"}}`, i, d))
		} else {
			tools = append(tools, fmt.Sprintf(`{"type":"function","function":{"name":"f%d","description":"%s"}}`, i, d))
		}
	}
	list := `"tools":[` + strings.Join(tools, ",") + `]}`
	if route == "messages" {
		return "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"` + text + `"}],` + list
	}
	return "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"` + text + `"}],` + list
}

// A search of a description that takes longer than the check may take costs
// neither the request nor the rewrite of its message. The next request is served
// while that search goes on.
func TestSecretDetection_ASearchThatDoesNotEndInTime(t *testing.T) {
	for _, where := range []string{"rule", "organization", "key policy"} {
		for _, failOpen := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/%v", where, failOpen), func(t *testing.T) {
				g := secretLimitGateway(t, where, "redact", nil, time.Second, failOpen, slowSecrets(1))
				for i, description := range []string{strings.Repeat("z", 60_000), "use " + definitionSecret} {
					path, body := toolBody("chat", "my "+definitionSecret, description)
					code, reply := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return body }}, "", nil)
					if code != http.StatusOK || g.providerCalls() != i+1 {
						t.Fatalf("request %d: status %d, provider calls %d: %s", i+1, code, g.providerCalls(), reply)
					}
					if sent := g.calls.bodies[i]; strings.Contains(sent, definitionSecret) || !strings.Contains(sent, `"my [REDACTED:aws_access_key]"`) {
						t.Errorf("request %d: sent %.400s, want the message rewritten", i+1, sent)
					}
					if i == 0 {
						if record := fmt.Sprint(g.entry(t)["guardrail_results"]); !strings.Contains(record, "the tools and other fields were not read completely") {
							t.Errorf("record %s, want that the rest was not read", record)
						}
					}
				}
			})
		}
	}
}

// A check that does not come back in time after the messages are done costs the
// rewrite of the tools and nothing else. With the action redact, one that is
// not done with the messages in time is unavailable (503) whatever fail_open
// says. The check goes on reading and writing its tools.
func TestSecretDetection_ACheckThatDoesNotComeBackInTime(t *testing.T) {
	const limit = 300 * time.Millisecond
	slow := strings.Repeat("z", 4000) // searched without a goroutine, which nothing stops
	var running sync.WaitGroup
	defer running.Wait()
	for _, where := range []string{"rule", "organization", "key policy"} {
		for _, route := range []string{"chat", "messages"} {
			for _, failOpen := range []bool{false, true} {
				for _, in := range []string{"tool", "message"} {
					t.Run(fmt.Sprintf("%s/%s/%v/%s", where, route, failOpen, in), func(t *testing.T) {
						g := secretLimitGateway(t, where, "redact", nil, limit, failOpen, trackedCheck{slowSecrets(8), &running})
						text, tool := "my "+definitionSecret, slow
						if in == "message" {
							text, tool = text+slow, "a tool"
						}
						path, body := toolBody(route, text, tool, "use "+definitionSecret)
						code, reply := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return body }}, "", nil)
						if in == "message" {
							if code != http.StatusServiceUnavailable || g.providerCalls() != 0 {
								t.Errorf("status %d, provider calls %d, want 503 and none: %.300s", code, g.providerCalls(), reply)
							}
							return
						}
						if code != http.StatusOK || g.providerCalls() != 1 {
							t.Fatalf("status %d, provider calls %d, want 200 and 1: %.300s", code, g.providerCalls(), reply)
						}
						sent, record := g.calls.bodies[0], fmt.Sprint(g.entry(t)["guardrail_results"])
						if !strings.Contains(sent, `"my [REDACTED:aws_access_key]"`) || !strings.Contains(sent, `"use `+definitionSecret+`"`) {
							t.Errorf("sent %.300s, want the message rewritten and the tools as they were", sent)
						}
						if !strings.Contains(record, "aws_access_key (1 found)") || !strings.Contains(record, "the tools and other fields were not read completely") || strings.Contains(record, "AKIA") {
							t.Errorf("record %s, want the secret of the message and that the rest was not read", record)
						}
					})
				}
			}
		}
	}
}

// trackedCheck is a check whose runs are counted until they end.
type trackedCheck struct {
	*secrets.SecretsGuardrail
	running *sync.WaitGroup
}

func (c trackedCheck) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	c.running.Add(1)
	defer c.running.Done()
	return c.SecretsGuardrail.Check(ctx, input)
}

// A request whose messages are checked in time goes on when there is no time to
// read all of its tools: the messages and what was read are rewritten, and the
// record and the gateway's log say that the rest was not read.
func TestSecretDetection_ToolsThatDoNotFitIntoTheTime(t *testing.T) {
	const unread = "the tools and other fields were not read completely"
	const warning = "guardrail did not read the tools and other fields of a request completely"
	logs := &lockedLog{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	defer slog.SetDefault(previous)

	one := []string{"use " + definitionSecret, strings.Repeat(nearMiss, 40_000) + definitionSecret}
	// Each of these fits into the time by its size, and together they take many times
	// the time on any machine. They are larger than what the check waits for to its
	// end, so on a slow machine it gives the search up and is still in time.
	many := []string{"use " + definitionSecret}
	for range 300 {
		many = append(many, strings.Repeat("z", 5000))
	}
	for _, m := range definitionModes {
		for _, where := range []string{"rule", "organization", "key policy"} {
			for _, route := range []string{"chat", "messages"} {
				for _, failOpen := range []bool{false, true} {
					for name, tools := range map[string][]string{"one large text": one, "many texts": many} {
						if m.action == "block" && where == "key policy" || name == "many texts" && (m.name != "redact" || route != "chat" || failOpen) {
							continue // it refuses every request with a tool; many texts take long, so once is enough
						}
						text, masked := "my "+definitionSecret, "my "+m.mask
						if m.action == "block" {
							text, masked = "hi", "hi" // a match in a message refuses the request
						}
						t.Run(fmt.Sprintf("%s/%s/%s/%v/%s", m.name, where, route, failOpen, name), func(t *testing.T) {
							check := secrets.New(m.cfg)
							if name == "many texts" {
								check = slowSecrets(1)
							}
							g := secretLimitGateway(t, where, m.action, m.cfg, time.Second, failOpen, check)
							path, body := toolBody(route, text, tools...)
							logs.take()
							code, reply := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return body }}, "", nil)
							if code != http.StatusOK || g.providerCalls() != 1 {
								t.Fatalf("status %d, provider calls %d, want 200 and 1: %s", code, g.providerCalls(), reply)
							}
							if sent := g.calls.bodies[0]; !strings.Contains(sent, `"`+masked+`"`) || !strings.Contains(sent, `"use `+m.mask+`"`) {
								t.Errorf("sent %.400s, want the message and the first description rewritten", sent)
							}
							if record := fmt.Sprint(g.entry(t)["guardrail_results"]); !strings.Contains(record, unread) || strings.Contains(record, "AKIA") {
								t.Errorf("record %s, want that the rest was not read", record)
							}
							if log := logs.take(); !strings.Contains(log, `"level":"WARN","msg":"`+warning+`","guardrail":"secret-detection"}`) || strings.Contains(log, definitionSecret) {
								t.Errorf("the gateway's log has no warning, or holds the secret: %.600s", log)
							}
						})
					}
				}
			}
		}
	}

	// With nothing found there is a record too, and it says nothing else.
	for _, where := range []string{"rule", "organization", "key policy"} {
		g := secretLimitGateway(t, where, "redact", nil, time.Second, false)
		path, body := toolBody("chat", "hi", strings.Repeat(nearMiss, 40_000))
		code, _, header := g.sendCapturingHeaders(t, otherAPISurface{path: path, body: func(string) string { return body }}, "")
		record := fmt.Sprint(g.entry(t)["guardrail_results"])
		if code != http.StatusOK || !strings.Contains(record, "message:"+unread) || !strings.Contains(record, "outcome:logged") || header.Get("x-agentcc-guardrail-triggered") != "true" {
			t.Errorf("%s: status %d, record %s, headers %v", where, code, record, header)
		}
	}
}

// A check that has no time for the messages themselves is unavailable: the
// action redact returns 503 whatever fail_open says, while a check's own
// remediation follows fail_open.
func TestSecretDetection_MessagesThatDoNotFitIntoTheTime(t *testing.T) {
	text := strings.Repeat(nearMiss, 100_000) // more than 100 ms on a fast machine
	for _, m := range definitionModes[:2] {
		for _, where := range []string{"rule", "organization", "key policy"} {
			for _, route := range []string{"chat", "messages"} {
				for _, failOpen := range []bool{false, true} {
					g := secretLimitGateway(t, where, m.action, m.cfg, time.Millisecond, failOpen)
					path, body := toolBody(route, text, "a tool")
					code, reply := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return body }}, "", nil)
					want := http.StatusServiceUnavailable
					if failOpen && m.name != "redact" {
						want = http.StatusOK
					}
					if code != want {
						t.Errorf("%s, %s, %s, fail_open %v: status %d, want %d: %.300s", m.name, where, route, failOpen, code, want, reply)
					}
				}
			}
		}
	}
}

// A request with a secret in a place that is sent as it is has the response
// header that says a guardrail triggered, on every route, under action log
// with a check's own remediation (redact refuses the request with 403).
func TestSecretDetection_ASentPlaceHasTheTriggeredHeader(t *testing.T) {
	for _, tc := range []struct{ name, path, body string }{
		{"chat", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}],"stop":["SECRET"]}`},
		{"chat, stream", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}],"stop":["SECRET"]}`},
		{"messages", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"hi"}],"stop_sequences":["SECRET"]}`},
		{"messages, stream", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hi"}],"stop_sequences":["SECRET"]}`},
		{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi","text":{"format":{"type":"json_schema","name":"r","schema":{"enum":["SECRET"]}}}}`},
		{"responses, stream", "/v1/responses", `{"model":"gpt-4o","input":"hi","stream":true,"text":{"format":{"type":"json_schema","name":"r","schema":{"enum":["SECRET"]}}}}`},
		{"gemini", "/v1beta/models/" + postBlockGemini + ":generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"stopSequences":["SECRET"]}}`},
		{"gemini, stream", "/v1beta/models/" + postBlockGemini + ":streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"stopSequences":["SECRET"]}}`},
	} {
		for _, where := range []string{"rule", "organization", "key policy"} {
			for text, want := range map[string]string{definitionSecret: "true", "END": ""} {
				cfg := map[string]any{"remediation": "mask"}
				g := definitionGateway(t, where, "secret-detection", "log", cfg, secrets.New(cfg))
				body := strings.ReplaceAll(tc.body, "SECRET", text)
				code, reply, header := g.sendCapturingHeaders(t, otherAPISurface{path: tc.path, body: func(string) string { return body }}, "")
				if got := header.Get("x-agentcc-guardrail-triggered"); code != http.StatusOK || got != want || g.providerCalls() != 1 {
					t.Errorf("%s, %s: status %d, header %q, want %q: %.300s", tc.name, where, code, got, want, reply)
				}
				if stream := strings.HasPrefix(header.Get("Content-Type"), "text/event-stream"); stream != strings.Contains(tc.name, "stream") {
					t.Errorf("%s, %s: content type %q", tc.name, where, header.Get("Content-Type"))
				}
			}
		}
	}
}
