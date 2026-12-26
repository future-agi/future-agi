package restmcp

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"os"
	"strings"
	"testing"
)

type workflowCassette struct {
	Format string `json:"format"`
	Kind   string `json:"kind"`
	HTTP   struct {
		Exchanges []workflowExchange `json:"exchanges"`
	} `json:"http"`
}

type workflowExchange struct {
	Tool      string         `json:"tool"`
	Arguments map[string]any `json:"arguments"`
	Request   struct {
		Method string `json:"method"`
		Path   string `json:"path"`
	} `json:"request"`
	Response struct {
		Status  int                 `json:"status"`
		Headers map[string][]string `json:"headers"`
		Body    struct {
			JSON   json.RawMessage `json:"json,omitempty"`
			Base64 string          `json:"base64,omitempty"`
		} `json:"body"`
	} `json:"response"`
}

func loadWorkflowCassette(t *testing.T, rel string) workflowCassette {
	t.Helper()
	raw, err := os.ReadFile(repoPath(t, "agentcc-gateway/catalog/connectors/"+rel))
	if err != nil {
		t.Fatalf("read cassette %s: %v", rel, err)
	}
	var c workflowCassette
	if err := json.Unmarshal(raw, &c); err != nil {
		t.Fatalf("parse cassette %s: %v", rel, err)
	}
	if len(c.HTTP.Exchanges) == 0 {
		t.Fatalf("cassette %s has no exchanges", rel)
	}
	return c
}

func cassetteHandler(t *testing.T, c workflowCassette) http.HandlerFunc {
	t.Helper()
	return func(w http.ResponseWriter, r *http.Request) {
		for _, ex := range c.HTTP.Exchanges {
			if r.Method == ex.Request.Method && r.URL.Path == ex.Request.Path {
				for k, vals := range ex.Response.Headers {
					for _, v := range vals {
						w.Header().Add(k, v)
					}
				}
				w.WriteHeader(ex.Response.Status)
				if len(ex.Response.Body.JSON) > 0 {
					_, _ = w.Write(ex.Response.Body.JSON)
					return
				}
				if ex.Response.Body.Base64 != "" {
					b, err := base64.StdEncoding.DecodeString(ex.Response.Body.Base64)
					if err != nil {
						t.Errorf("invalid base64 in cassette: %v", err)
						return
					}
					_, _ = w.Write(b)
				}
				return
			}
		}
		http.Error(w, "unexpected cassette request: "+r.Method+" "+r.URL.Path, http.StatusNotFound)
	}
}

func callWorkflowTool(t *testing.T, rt *runtimeUnder, path, tool string, args map[string]any, headers ...string) toolResult {
	t.Helper()
	payload, err := json.Marshal(map[string]any{
		"jsonrpc": "2.0",
		"id":      1,
		"method":  "tools/call",
		"params": map[string]any{
			"name":      tool,
			"arguments": args,
		},
	})
	if err != nil {
		t.Fatalf("marshal tools/call: %v", err)
	}
	reply := rt.post(t, path, string(payload), headers...)
	if reply.Status != http.StatusOK || reply.Error != nil {
		t.Fatalf("tools/call %s failed: status=%d err=%+v raw=%s", tool, reply.Status, reply.Error, reply.Raw)
	}
	var res toolResult
	if err := json.Unmarshal(reply.Result, &res); err != nil {
		t.Fatalf("unmarshal toolResult for %s: %v", tool, err)
	}
	if res.IsError {
		t.Fatalf("tool %s returned isError=true: %+v", tool, res.Content)
	}
	return res
}

func TestTop30GmailFiltersCassetteReplay(t *testing.T) {
	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatalf("loadRepoCatalog: %v", err)
	}
	app := compileOne(t, cat.Records, "gmail")
	c := loadWorkflowCassette(t, "apps/gmail/providers/futureagi-rest/fixtures/cassettes/gmail.filters.cassette.json")
	fake := newVendorFake(t, cassetteHandler(t, c))
	rt := startRuntime(t, []*App{app}, map[string]string{gmailOrigin: fake.URL})

	for _, ex := range c.HTTP.Exchanges {
		res := callWorkflowTool(t, rt, app.Path, ex.Tool, ex.Arguments, "Authorization", "Bearer "+testToken)
		if len(res.Content) == 0 || res.Content[0].Text == "" {
			t.Fatalf("gmail %s returned empty content", ex.Tool)
		}
		if strings.Contains(res.Content[0].Text, testToken) {
			t.Fatalf("gmail %s leaked bearer token in output", ex.Tool)
		}
		if ex.Tool == "create_filter" && !strings.Contains(res.Content[0].Text, "ANe1Bmj-created-2") {
			t.Fatalf("gmail create_filter output missing created filter id: %s", res.Content[0].Text)
		}
		if ex.Tool == "list_filters" && !strings.Contains(res.Content[0].Text, "ANe1Bmj-existing-1") {
			t.Fatalf("gmail list_filters output missing existing filter id: %s", res.Content[0].Text)
		}
	}
}

func TestTop30TwilioRecordingsAndMediaCassetteReplay(t *testing.T) {
	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatalf("loadRepoCatalog: %v", err)
	}
	app := compileOne(t, cat.Records, "twilio")
	c := loadWorkflowCassette(t, "apps/twilio/providers/futureagi-rest/fixtures/cassettes/twilio.recordings.cassette.json")
	fake := newVendorFake(t, cassetteHandler(t, c))
	rt := startRuntime(t, []*App{app}, map[string]string{"https://api.twilio.com": fake.URL})

	for _, ex := range c.HTTP.Exchanges {
		res := callWorkflowTool(t, rt, app.Path, ex.Tool, ex.Arguments, "Authorization", "Basic "+testAPIKey)
		if len(res.Content) == 0 || res.Content[0].Text == "" {
			t.Fatalf("twilio %s returned empty content", ex.Tool)
		}
		if strings.Contains(res.Content[0].Text, testAPIKey) {
			t.Fatalf("twilio %s leaked credential in output", ex.Tool)
		}
		if ex.Tool == "get_recording_media" {
			var env struct {
				ContentType string `json:"content_type"`
				ByteLength  int    `json:"byte_length"`
				Encoding    string `json:"encoding"`
				DataBase64  string `json:"data_base64"`
			}
			if err := json.Unmarshal([]byte(res.Content[0].Text), &env); err != nil {
				t.Fatalf("twilio get_recording_media expected JSON audio envelope, got %q: %v", res.Content[0].Text, err)
			}
			if env.ContentType != "audio/mpeg" || env.Encoding != "base64" || env.DataBase64 != "SUQzAwAAAAAAFlRFTkMAAAAFAAAARmFrZQ==" || env.ByteLength == 0 {
				t.Fatalf("unexpected twilio media envelope: %+v", env)
			}
		}
	}
}

func TestTop30JiraIssuesCassetteReplay(t *testing.T) {
	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatalf("loadRepoCatalog: %v", err)
	}
	app := compileOne(t, cat.Records, "jira")
	c := loadWorkflowCassette(t, "apps/jira/providers/futureagi-rest/fixtures/cassettes/jira.issues.cassette.json")
	fake := newVendorFake(t, cassetteHandler(t, c))
	rt := startRuntime(t, []*App{app}, map[string]string{"https://acme.atlassian.net": fake.URL})

	for _, ex := range c.HTTP.Exchanges {
		res := callWorkflowTool(
			t, rt, app.Path, ex.Tool, ex.Arguments,
			"X-Atlassian-Email", "ops@example.com",
			"X-Atlassian-API-Token", testAPIKey,
			"X-Jira-Site-URL", "https://acme.atlassian.net",
		)
		if len(res.Content) == 0 || res.Content[0].Text == "" {
			t.Fatalf("jira %s returned empty content", ex.Tool)
		}
		if strings.Contains(res.Content[0].Text, testAPIKey) {
			t.Fatalf("jira %s leaked API token in output", ex.Tool)
		}
		if ex.Tool == "get_issue" && !strings.Contains(res.Content[0].Text, "ENG-42") {
			t.Fatalf("jira get_issue missing ENG-42: %s", res.Content[0].Text)
		}
	}
}
