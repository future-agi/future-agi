package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// oneFieldRoutes are the routes that read metadata from a JSON body. FIELDS is
// where the members of a test go.
var oneFieldRoutes = []struct{ name, path, body string }{
	{"chat", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hi"}]FIELDS}`},
	{"responses", "/v1/responses", `{"model":"gpt-5.5","input":"hi"FIELDS}`},
	{"completions", "/v1/completions", `{"model":"gpt-3.5-turbo-instruct","prompt":"hi"FIELDS}`},
	{"embeddings", "/v1/embeddings", `{"model":"text-embedding-3-small","input":"hi"FIELDS}`},
	{"messages", "/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]FIELDS}`},
}

var applicationSchema = &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", PropertyType: "string", Required: true}}}

// oneFieldSend returns a send whose result is all that a caller and the provider
// see of a call: the status, the error code, the kind of answer and the body
// that the provider got.
func oneFieldSend(t *testing.T, enforce string) func(path, body, fields string) string {
	t.Helper()
	srv, wire, _ := routeR2Server(t, routeR2Options{})
	releaseTestServer(t, srv)
	if _, err := srv.keyStore.Update("cfg_1", nil, nil, nil, nil, nil, enforce); err != nil {
		t.Fatal(err)
	}
	srv.TenantStore.Set("org-r2", &tenant.OrgConfig{MetadataSchema: applicationSchema})
	return func(path, body, fields string) string {
		_, before := wire.snapshot()
		w := routeR2Send(srv, path, strings.Replace(body, "FIELDS", fields, 1), "a")
		_, sent := wire.snapshot()
		var refusal struct{ Error struct{ Code string } }
		_ = json.Unmarshal(w.Body.Bytes(), &refusal)
		return fmt.Sprintf("%d %s %s %s", w.Code, refusal.Error.Code, w.Header().Get("Content-Type"), sent[len(before):])
	}
}

// oneFieldMetadata are values of metadata that get different answers.
func oneFieldMetadata() []string {
	many := make([]string, MaxCallerMetadataKeys+1)
	for i := range many {
		many[i] = fmt.Sprintf(`"k%d":"v"`, i)
	}
	return []string{
		`{"application":"billing"}`, `{"application":3}`, `{}`, `null`, `7`,
		`{"application":"billing",` + strings.Join(many, ",") + `}`,
		`{"application":"billing","agent":{"max_cost_usd":"0.01"}}`,
	}
}

func TestAFieldIsReadAndSentByItsExactName(t *testing.T) {
	for _, enforce := range []string{"reject", "off"} {
		send := oneFieldSend(t, enforce)
		for _, route := range oneFieldRoutes[:4] {
			fields := map[string][]string{"metadata": oneFieldMetadata()}
			if route.name == "chat" || route.name == "responses" {
				fields["stream"] = []string{"true", "false", "null"}
				fields["background"] = []string{"true", "false", "null"}
				fields["session_id"] = []string{`"a"`, `"b"`}
			}
			for field, values := range fields {
				other := strings.ToUpper(field[:1]) + field[1:]
				ruleMet := ""
				if field != "metadata" {
					ruleMet = `,"metadata":{"application":"billing"}`
				}
				for _, value := range values {
					want := send(route.path, route.body, fmt.Sprintf(`%s,"%s":%s`, ruleMet, field, value))
					for _, second := range values {
						bodies := []string{
							fmt.Sprintf(`,"%s":%s,"%s":%s`, field, value, other, second),
							fmt.Sprintf(`,"%s":%s,"%s":%s`, other, second, field, value),
						}
						if route.name != "chat" || value != "null" { // chat skips a null, and sends what it read
							bodies = append(bodies, fmt.Sprintf(`,"%s":%s,"%s":%s`, field, second, field, value))
						}
						for _, members := range bodies {
							if got := send(route.path, route.body, ruleMet+members); got != want {
								t.Errorf("%s, enforcement %s, %.120s:\n got %.400s\nwant %.400s", route.name, enforce, members, got, want)
							}
						}
					}
				}
			}
		}
	}
}

func TestAFieldInOneOtherSpellingIsServed(t *testing.T) {
	send := oneFieldSend(t, "reject")
	const metadata = `,"metadata":{"application":"billing"}`
	for _, route := range oneFieldRoutes {
		want := send(route.path, route.body, metadata)
		if !strings.HasPrefix(want, "200 ") {
			t.Fatalf("%s: %s", route.name, want)
		}
		for _, name := range []string{"Metadata", "METADATA", `met\u0061data`} {
			got := send(route.path, route.body, `,"`+name+`":{"application":"billing"}`)
			if name == `met\u0061data` {
				got = strings.ReplaceAll(got, name, "metadata")
			}
			if got != want {
				t.Errorf("%s, %s:\n got %s\nwant %s", route.name, name, got, want)
			}
		}
	}
	chat, responses := oneFieldRoutes[0], oneFieldRoutes[1]
	for _, field := range []string{"stream", "background"} {
		other := strings.ToUpper(field[:1]) + field[1:]
		// Chat reads these two by their exact name.
		if got, want := send(chat.path, chat.body, metadata+`,"`+other+`":true`), send(chat.path, chat.body, metadata); got != want {
			t.Errorf("chat, %s:\n got %s\nwant %s", other, got, want)
		}
		// Responses reads them in any spelling.
		if got, want := send(responses.path, responses.body, metadata+`,"`+other+`":true`), send(responses.path, responses.body, metadata+`,"`+field+`":true`); got != want {
			t.Errorf("responses, %s:\n got %s\nwant %s", other, got, want)
		}
	}
}

func TestResponsesValueOfTheWrongTypeIsRefused(t *testing.T) {
	send := oneFieldSend(t, "off")
	route := oneFieldRoutes[1]
	for _, fields := range []string{`,"stream":0,"stream":true`, `,"stream":true,"Stream":7`, `,"background":"no","background":false`} {
		if got := send(route.path, route.body, fields); !strings.HasPrefix(got, "400 invalid_json ") {
			t.Errorf("%s: %s", fields, got)
		}
	}
}

func TestResponsesCallIsCountedByTheExactName(t *testing.T) {
	charge := func(fields string) string {
		g := newResponsesBillingGateway(t)
		before := g.balance(t)
		r := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"gpt-4o","input":"hi"`+fields+`}`))
		r.Header.Set("Authorization", "Bearer "+respManagedKey)
		r.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code == http.StatusOK {
			g.probe.last(t, 1)
		}
		return fmt.Sprintf("%d, %d calls, %d micro-dollars", w.Code, g.up.calls.Load(), before-g.balance(t))
	}
	for _, field := range []string{"stream", "background"} {
		other := strings.ToUpper(field[:1]) + field[1:]
		for _, value := range []string{"true", "false"} {
			want := charge(fmt.Sprintf(`,"%s":%s`, field, value))
			for _, fields := range []string{
				fmt.Sprintf(`,"%s":%s`, other, value),
				fmt.Sprintf(`,"%s":%s,"%s":true`, field, value, other),
				fmt.Sprintf(`,"%s":%s,"%s":false`, field, value, other),
				fmt.Sprintf(`,"%s":true,"%s":%s`, other, field, value),
				fmt.Sprintf(`,"%s":false,"%s":%s`, other, field, value),
			} {
				if got := charge(fields); got != want {
					t.Errorf("%s: %s, want %s", fields, got, want)
				}
			}
		}
	}
}

// The value that the metadata rule reads when a job is submitted is the value
// that its later chat call carries.
func TestScheduledJobIsSubmittedAsItRuns(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil)
	if _, err := f.srv.keyStore.Update("fixture-id", nil, nil, nil, nil, nil, "reject"); err != nil {
		t.Fatal(err)
	}
	org := *f.srv.TenantStore.Get("alpha")
	org.MetadataSchema = applicationSchema
	f.srv.TenantStore.Set("alpha", &org)
	const ok, wrong = `{"application":"billing"}`, `{"application":3}`
	request := func(name, members string) string {
		return `"` + name + `":{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]` + members + `}`
	}
	for _, tc := range []struct {
		body   string
		status int
	}{
		{request("request", `,"metadata":`+ok), http.StatusCreated},
		{request("Request", `,"Metadata":`+ok), http.StatusCreated},
		{request("request", `,"metadata":`+ok+`,"Metadata":`+wrong), http.StatusCreated},
		{request("request", `,"metadata":`+ok) + "," + request("Request", `,"metadata":`+wrong), http.StatusCreated},
		{request("request", `,"Metadata":`+wrong+`,"METADATA":`+ok), http.StatusCreated},
		{request("request", `,"metadata":`+ok+`,"Temperature":"hot","TEMPERATURE":0.5`), http.StatusCreated},
		{request("request", `,"METADATA":`+ok+`,"Metadata":`+wrong), http.StatusBadRequest},
		{request("request", `,"metadata":`+wrong+`,"Metadata":`+ok), http.StatusBadRequest},
		{request("Request", `,"metadata":`+ok) + "," + request("request", `,"metadata":`+wrong), http.StatusBadRequest},
	} {
		at := time.Now().Add(time.Second).Format(time.RFC3339Nano)
		w := f.request(http.MethodPost, "/v1/scheduled", scheduledCreator, fmt.Sprintf(`{"scheduled_at":%q,"webhook_url":"https://example.invalid/done",%s}`, at, tc.body))
		if w.Code != tc.status {
			t.Errorf("%s: %d %s, want %d", tc.body, w.Code, w.Body, tc.status)
		}
		if w.Code != http.StatusCreated {
			if !strings.Contains(w.Body.String(), `"metadata_required"`) {
				t.Errorf("%s: refused for another reason: %s", tc.body, w.Body)
			}
			continue
		}
		var job struct{ ID, Status, Error string }
		if err := json.Unmarshal(w.Body.Bytes(), &job); err != nil {
			t.Fatal(err)
		}
		f.wait(t)
		if err := json.Unmarshal(f.request(http.MethodGet, "/v1/scheduled/"+job.ID, scheduledCreator, "").Body.Bytes(), &job); err != nil || job.Status != "completed" {
			t.Errorf("%s: the job is %s, %s (%v)", tc.body, job.Status, job.Error, err)
		}
	}
}
