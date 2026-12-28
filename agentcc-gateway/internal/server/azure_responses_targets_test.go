package server

import (
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

// azureCannot are the answers of an Azure resource that cannot serve a call of the
// Responses API: it has no such API, its model does not work with it, there is no such
// deployment, or the key has no right to it.
var azureCannot = []struct {
	name       string
	status     int
	body       string
	remembered bool // it stays so for a while
}{
	{"no Responses API", http.StatusNotFound, `{"error":{"code":"404","message":"Resource not found"}}`, true},
	{"a model without it", http.StatusBadRequest, `{"error":{"code":"OperationNotSupported","message":"The responses operation does not work with the specified model, gpt-35-turbo."}}`, true},
	{"no such deployment", http.StatusNotFound, `{"error":{"code":"DeploymentNotFound","message":"The API deployment for this resource does not exist."}}`, false},
	{"a wrong key", http.StatusUnauthorized, `{"error":{"code":"401","message":"Access denied due to invalid subscription key or wrong API endpoint."}}`, false},
	{"a key without the right", http.StatusForbidden, `{"error":{"code":"403","message":"The principal lacks the required data action."}}`, false},
}

// An OpenAI entry and an Azure entry serve one model with a routing strategy and a
// failover. When Azure cannot serve the Responses API, OpenAI answers every call,
// whatever statuses the failover names, as if Azure were not one of the targets.
func TestResponsesPassAnAzureTargetOverThatCannotServeThem(t *testing.T) {
	const calls = 6
	for _, cannot := range azureCannot {
		for _, strategy := range []string{"round-robin", "weighted", "least-latency"} {
			for name, statuses := range map[string][]int{"usual statuses": nil, "only 500": {500}} {
				for _, azureFirst := range []bool{true, false} {
					for _, stream := range []bool{false, true} {
						t.Run(fmt.Sprintf("%s/%s/%s/azure first=%t/stream=%t", cannot.name, strategy, name, azureFirst, stream), func(t *testing.T) {
							var asked atomic.Int32
							azure := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
								if r.Method != http.MethodPost {
									fmt.Fprint(w, `{"data":[]}`)
									return
								}
								asked.Add(1)
								w.WriteHeader(cannot.status)
								fmt.Fprint(w, cannot.body)
							}))
							t.Cleanup(azure.Close)
							openAI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
								raw, _ := io.ReadAll(r.Body)
								if r.URL.Path != "/v1/responses" {
									fmt.Fprint(w, `{"data":[]}`)
									return
								}
								const answer = `{"id":"resp_1","object":"response","status":"completed","model":"m","output":[{"id":"msg_1","type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"ok","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`
								if strings.Contains(string(raw), `"stream":true`) {
									w.Header().Set("Content-Type", "text/event-stream")
									fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer)
									return
								}
								fmt.Fprint(w, answer)
							}))
							t.Cleanup(openAI.Close)

							cfg := config.DefaultConfig()
							cfg.Providers = map[string]config.ProviderConfig{
								"openai": {BaseURL: openAI.URL, APIKey: "k", APIFormat: "openai", Models: []string{"m"}},
								"azure":  {BaseURL: azure.URL, APIKey: "k", APIFormat: "azure", Models: []string{"m"}},
							}
							targets := []config.RoutingTargetConfig{{Provider: "azure", Weight: 1}, {Provider: "openai", Weight: 1}}
							if !azureFirst {
								targets[0], targets[1] = targets[1], targets[0]
							}
							cfg.Routing.DefaultStrategy = strategy
							cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": targets}
							cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnStatusCodes: statuses}
							_, gateway := adaptiveServer(t, cfg)

							var got []string
							served := 0
							for range calls {
								resp, err := gateway.Client().Post(gateway.URL+"/v1/responses", "application/json", strings.NewReader(fmt.Sprintf(`{"model":"m","input":"hi","stream":%t}`, stream)))
								if err != nil {
									t.Fatal(err)
								}
								body, _ := io.ReadAll(resp.Body)
								resp.Body.Close()
								if resp.StatusCode == http.StatusOK && strings.Contains(string(body), `"text":"ok"`) {
									served++
								}
								got = append(got, fmt.Sprint(resp.StatusCode))
							}
							if served != calls {
								t.Errorf("served %d of %d: %s; Azure was asked %d times", served, calls, strings.Join(got, " "), asked.Load())
							}
							if n := int(asked.Load()); cannot.remembered && n > 1 {
								t.Errorf("Azure was asked %d times, want once", n)
							}
						})
					}
				}
			}
		}
	}
}

// With nobody else to ask, the caller gets Azure's own answer, and 501 while the
// gateway remembers that no target has this API.
func TestResponsesOfAzureTargetsOnlyThatCannotServeThem(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			azure := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				w.WriteHeader(azureCannot[1].status)
				fmt.Fprint(w, azureCannot[1].body)
			}))
			t.Cleanup(azure.Close)
			cfg := config.DefaultConfig()
			entry := config.ProviderConfig{BaseURL: azure.URL, APIKey: "k", APIFormat: "azure", Models: []string{"m"}}
			cfg.Providers = map[string]config.ProviderConfig{"east": entry, "west": entry}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": {{Provider: "east", Weight: 1}, {Provider: "west", Weight: 1}}}
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3}
			_, gateway := adaptiveServer(t, cfg)
			for i, want := range []struct {
				status int
				text   string
			}{{http.StatusBadRequest, "does not work with the specified model"}, {http.StatusNotImplemented, "not_supported"}} {
				resp, err := gateway.Client().Post(gateway.URL+"/v1/responses", "application/json", strings.NewReader(fmt.Sprintf(`{"model":"m","input":"hi","stream":%t}`, stream)))
				if err != nil {
					t.Fatal(err)
				}
				body, _ := io.ReadAll(resp.Body)
				resp.Body.Close()
				if resp.StatusCode != want.status || !strings.Contains(string(body), want.text) {
					t.Errorf("call %d -> %d %s, want %d and %q", i+1, resp.StatusCode, body, want.status, want.text)
				}
			}
		})
	}
}

// A call that Azure refuses and OpenAI answers costs what OpenAI's call costs, once.
func TestAnAzureTargetThatIsPassedOverCostsNothing(t *testing.T) {
	const model = "gpt-5.5"
	info, ok := testModelDBPtr().Load().Get(model)
	if !ok || info.Pricing.InputPerToken == 0 {
		t.Fatal("no price for " + model)
	}
	want := 120*info.Pricing.InputPerToken + 40*info.Pricing.OutputPerToken
	for _, cannot := range azureCannot {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", cannot.name, stream), func(t *testing.T) {
				var asked atomic.Int32
				azure := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						fmt.Fprint(w, `{"data":[]}`)
						return
					}
					asked.Add(1)
					w.WriteHeader(cannot.status)
					fmt.Fprint(w, cannot.body)
				}))
				t.Cleanup(azure.Close)
				openAI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					const answer = `{"id":"resp_1","object":"response","status":"completed","model":"gpt-5.5","output":[{"id":"msg_1","type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"ok","annotations":[]}]}],"usage":{"input_tokens":120,"output_tokens":40,"total_tokens":160}}`
					switch {
					case r.URL.Path != "/v1/responses":
						fmt.Fprint(w, `{"data":[]}`)
					case stream:
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer)
					default:
						fmt.Fprint(w, answer)
					}
				}))
				t.Cleanup(openAI.Close)
				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"openai": {BaseURL: openAI.URL, APIKey: "k", APIFormat: "openai", Models: []string{model}},
					"azure":  {BaseURL: azure.URL, APIKey: "k", APIFormat: "azure", Models: []string{model}},
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{model: {{Provider: "openai", Weight: 1}, {Provider: "azure", Weight: 1}}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnStatusCodes: []int{500}}
				probe := &okLogProbe{}
				_, gateway := adaptiveServer(t, cfg, costplugin.New(true, testModelDBPtr().Load, nil, nil), probe)
				for call := 1; call <= 4; call++ {
					probe.mu.Lock()
					probe.meta = nil
					probe.mu.Unlock()
					resp, err := gateway.Client().Post(gateway.URL+"/v1/responses", "application/json", strings.NewReader(fmt.Sprintf(`{"model":%q,"input":"hi","stream":%t}`, model, stream)))
					if err != nil {
						t.Fatal(err)
					}
					_, _ = io.Copy(io.Discard, resp.Body)
					resp.Body.Close()
					var cost string
					for range 100 { // the checks after a stream end a moment after its last byte
						probe.mu.Lock()
						cost = probe.meta["cost"]
						probe.mu.Unlock()
						if cost != "" {
							break
						}
						time.Sleep(10 * time.Millisecond)
					}
					got, _ := strconv.ParseFloat(cost, 64)
					if resp.StatusCode != http.StatusOK || math.Abs(got-want) > 1e-9 {
						t.Errorf("call %d -> %d with the cost %q, want %v", call, resp.StatusCode, cost, want)
					}
				}
				if asked.Load() == 0 {
					t.Error("Azure was never asked, so this shows nothing")
				}
			})
		}
	}
}
