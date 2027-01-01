package server

import (
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// azureResponses is a stand-in for the Responses API of an Azure resource. It has the
// model gpt-5.5 behind each deployment, and keeps the calls as they came.
type azureResponses struct {
	*httptest.Server
	mu     sync.Mutex
	calls  []string // method and path, with the query
	bodies []map[string]any
	keys   []string
	limit  bool // answers 429
}

func startAzureResponses(t *testing.T) *azureResponses {
	t.Helper()
	a := &azureResponses{}
	a.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/openai/v1/responses") {
			fmt.Fprint(w, `{"data":[]}`) // the look whether the resource can be reached
			return
		}
		raw, _ := io.ReadAll(r.Body)
		body := map[string]any{}
		_ = json.Unmarshal(raw, &body)
		a.mu.Lock()
		a.calls, a.bodies = append(a.calls, r.Method+" "+r.URL.RequestURI()), append(a.bodies, body)
		a.keys = append(a.keys, r.Header.Get("api-key")+r.Header.Get("Authorization"))
		n := len(a.calls)
		a.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		answer := func(id, status string) string {
			return fmt.Sprintf(`{"id":%q,"object":"response","status":%q,"background":%v,"model":"gpt-5.5","output":[{"id":"msg_1","type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"ok","annotations":[]}]}],"usage":{"input_tokens":120,"output_tokens":40,"total_tokens":160}}`,
				id, status, body["background"] == true)
		}
		id := fmt.Sprintf("resp_az_%d", n)
		switch {
		case a.limit:
			w.Header().Set("Retry-After", "7")
			w.WriteHeader(http.StatusTooManyRequests)
			fmt.Fprint(w, `{"error":{"code":"429","message":"synthetic: too many requests"}}`)
		case r.Method == http.MethodGet:
			fmt.Fprint(w, answer(strings.TrimPrefix(r.URL.Path, "/openai/v1/responses/"), "completed"))
		case body["stream"] == true:
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":%q,\"status\":\"in_progress\",\"output\":[]}}\n\n", id)
			fmt.Fprint(w, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"delta\":\"ok\"}\n\n")
			fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer(id, "completed"))
		case body["background"] == true:
			fmt.Fprint(w, answer(id, "queued"))
		default:
			fmt.Fprint(w, answer(id, "completed"))
		}
	}))
	t.Cleanup(a.Close)
	return a
}

// azureGateway is a gateway whose organization has an Azure entry of its own, with a
// deployment named as its model and one with a free name.
func azureGateway(t *testing.T, a *azureResponses) *okGateway {
	t.Helper()
	return newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
		cfg.Providers["azure"] = config.ProviderConfig{BaseURL: a.URL, APIKey: "operator-azure", APIFormat: "azure"}
		org.Providers["azure"] = &tenant.ProviderConfig{Enabled: true, APIKey: "org-azure", Models: []string{"gpt-5.5", "my-codex"}}
	})
}

func TestAzureEntryServesTheResponsesAPI(t *testing.T) {
	info, ok := okModelDB().Load().Get("gpt-5.5")
	if !ok || info.Pricing.InputPerToken == 0 {
		t.Fatal("no price for gpt-5.5")
	}
	cost := 120*info.Pricing.InputPerToken + 40*info.Pricing.OutputPerToken
	for _, stream := range []bool{false, true} {
		for model, deployment := range map[string]string{"azure/gpt-5.5": "gpt-5.5", "azure/my-codex": "my-codex", "my-codex": "my-codex"} {
			t.Run(fmt.Sprintf("%s/stream=%t", model, stream), func(t *testing.T) {
				a := startAzureResponses(t)
				g := azureGateway(t, a)
				w := g.send(t, "/v1/responses", "application/json", []byte(fmt.Sprintf(`{"model":%q,"stream":%t,"input":"hi","reasoning":{"effort":"low"}}`, model, stream)))
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"text":"ok"`) {
					t.Fatalf("-> %d %s", w.Code, w.Body)
				}
				if fmt.Sprint(a.calls) != "[POST /openai/v1/responses]" || a.keys[0] != "org-azure" {
					t.Errorf("calls %q with the keys %q", a.calls, a.keys)
				}
				if a.bodies[0]["model"] != deployment || fmt.Sprint(a.bodies[0]["reasoning"]) != "map[effort:low]" {
					t.Errorf("sent %v, want the deployment %s and the rest as it was", a.bodies[0], deployment)
				}
				row := g.logged(t)
				if got, _ := row["cost"].(float64); math.Abs(got-cost) > 1e-9 || fmt.Sprint(row["prompt_tokens"], row["completion_tokens"]) != "120 40" || row["provider"] != "azure" {
					t.Errorf("logged cost %v (want %v), tokens %v and %v, provider %v", row["cost"], cost, row["prompt_tokens"], row["completion_tokens"], row["provider"])
				}
			})
		}
	}
}

// A response is read again, and continued, at the resource that made it.
func TestAzureResponseIsReadAndContinuedWhereItWasMade(t *testing.T) {
	a := startAzureResponses(t)
	g := azureGateway(t, a)
	send := func(method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+okOrgKey)
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}
	if w := send("POST", "/v1/responses", `{"model":"azure/my-codex","background":true,"input":"hi"}`); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"queued"`) {
		t.Fatalf("in the background -> %d %s", w.Code, w.Body)
	}
	if w := send("GET", "/v1/responses/resp_az_1", ""); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"status":"completed"`) {
		t.Fatalf("read again -> %d %s", w.Code, w.Body)
	}
	if w := send("POST", "/v1/responses", `{"model":"azure/my-codex","previous_response_id":"resp_az_1","input":"and?"}`); w.Code != http.StatusOK {
		t.Fatalf("continued -> %d %s", w.Code, w.Body)
	}
	if last := a.bodies[len(a.bodies)-1]; last["previous_response_id"] != "resp_az_1" || last["model"] != "my-codex" {
		t.Errorf("sent previous_response_id %v for the model %v", last["previous_response_id"], last["model"])
	}
	want := "[POST /openai/v1/responses GET /openai/v1/responses/resp_az_1 POST /openai/v1/responses]"
	if fmt.Sprint(a.calls) != want || fmt.Sprint(a.keys) != "[org-azure org-azure org-azure]" {
		t.Errorf("calls %q with the keys %q, want %s with the organization's key", a.calls, a.keys, want)
	}
	if w := send("POST", "/v1/responses", `{"model":"azure/my-codex","previous_response_id":"resp_other","input":"and?"}`); w.Code != http.StatusNotFound || len(a.calls) != 3 {
		t.Errorf("a response that is not the organization's -> %d after %d calls", w.Code, len(a.calls))
	}
}

func TestAzureRefusalOfAResponseSaysHowLongToWait(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			a := startAzureResponses(t)
			a.limit = true
			w := azureGateway(t, a).send(t, "/v1/responses", "application/json", []byte(fmt.Sprintf(`{"model":"azure/my-codex","stream":%t,"input":"hi"}`, stream)))
			if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") != "7" || !strings.Contains(w.Body.String(), "synthetic: too many requests") {
				t.Errorf("-> %d, Retry-After %q: %s", w.Code, w.Header().Get("Retry-After"), w.Body)
			}
		})
	}
}
