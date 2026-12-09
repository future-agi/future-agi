package restmcp

import (
	"encoding/json"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const (
	mailgunKey    = "mg-synthetic-key-0123456789abcdef"
	mailgunUS     = "https://api.mailgun.net"
	mailgunKeyHdr = "X-Mailgun-API-Key"
	mailgunURLHdr = "X-Mailgun-API-URL"
)

// mailgunRecords is the repository catalog's Mailgun app and its compiled
// runtime app.
func mailgunRecords(t *testing.T) (*manifest.App, *App) {
	t.Helper()
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	return cat.Records.App("mailgun"), compileOne(t, cat.Records, "mailgun")
}

// TestMailgunSendMessageIsAWriteThatAsks: the record lists send_message, a
// write that reaches outside (openWorldHint) and asks before it runs.
func TestMailgunSendMessageIsAWriteThatAsks(t *testing.T) {
	rec, _ := mailgunRecords(t)
	p := rec.Providers[0]
	var send *manifest.Tool
	for _, tl := range p.AllTools() {
		if tl.Name == "send_message" {
			tl := tl
			send = &tl
		}
	}
	if send == nil {
		t.Fatal("the Mailgun record lists no send_message")
	}
	want := manifest.Annotations{ReadOnlyHint: false, DestructiveHint: false, IdempotentHint: false, OpenWorldHint: true}
	if send.Annotations != want {
		t.Errorf("annotations %+v, want %+v", send.Annotations, want)
	}
	if got := send.EffectivePosture(p.Tools.DefaultPosture); got != manifest.PostureAsk {
		t.Errorf("posture %q, want ask", got)
	}
	if send.Operation == nil || send.Operation.Method != "POST" || send.Operation.Path != "/v3/{domain_name}/messages" {
		t.Errorf("operation %+v, want POST /v3/{domain_name}/messages", send.Operation)
	}
	var schema struct {
		Encoding   string `json:"x-bodyEncoding"`
		Required   []string
		Properties struct {
			Body struct {
				Required   []string                   `json:"required"`
				AnyOf      []map[string][]string      `json:"anyOf"`
				Properties map[string]json.RawMessage `json:"properties"`
			} `json:"body"`
		} `json:"properties"`
	}
	if err := json.Unmarshal(send.InputSchema, &schema); err != nil {
		t.Fatal(err)
	}
	if schema.Encoding != "form" {
		t.Errorf("x-bodyEncoding %q, want form", schema.Encoding)
	}
	body := schema.Properties.Body
	if strings.Join(body.Required, ",") != "from,to,subject" {
		t.Errorf("body requires %v, want from, to, subject", body.Required)
	}
	if len(body.AnyOf) != 2 || body.AnyOf[0]["required"][0] != "text" || body.AnyOf[1]["required"][0] != "html" {
		t.Errorf("body anyOf %v, want one of text or html", body.AnyOf)
	}
	for _, f := range []string{"from", "to", "cc", "bcc", "subject", "text", "html", "tag", "testmode", "reply_to"} {
		if body.Properties[f] == nil {
			t.Errorf("body has no field %s", f)
		}
	}
	if !strings.Contains(strings.ToLower(send.Description), "test mode") || !strings.Contains(send.Description, "Example:") {
		t.Errorf("the description does not say what a test-mode send does and give an example: %s", send.Description)
	}
}

// TestMailgunSendMessageSendsAForm: through the runtime, the send goes to
// the connection's region host with HTTP Basic (user api) as every Mailgun
// tool does, as a form whose to key repeats once per recipient.
func TestMailgunSendMessageSendsAForm(t *testing.T) {
	_, app := mailgunRecords(t)
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"id": "<20261124.1@mg.example.com>", "message": "Queued. Thank you."}))
	rt := startRuntime(t, []*App{app}, map[string]string{mailgunUS: fake.URL})
	args := `{"domain_name":"mg.example.com","body":{"from":"Desk <desk@mg.example.com>","to":["ann@example.com","bob@example.com"],
	  "subject":"Hello","text":"Hi there","tag":["welcome"],"testmode":true,"reply_to":"help@example.com"}}`
	msg := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"send_message","arguments":` + args + `}}`
	r := rt.post(t, "/mailgun/mcp", msg, "MCP-Protocol-Version", "2025-11-25", mailgunKeyHdr, mailgunKey, mailgunURLHdr, mailgunUS)
	res := decodeCall(t, r)
	if res.IsError || !strings.Contains(res.text(), "Queued") {
		t.Fatalf("the send answered %s", res.text())
	}
	got := fake.requests()
	if len(got) != 1 {
		t.Fatalf("%d requests went out", len(got))
	}
	req := got[0]
	if req.Method != "POST" || req.Path != "/v3/mg.example.com/messages" {
		t.Errorf("request %s %s", req.Method, req.Path)
	}
	if req.Header.Get("Authorization") != basicHeader("api", mailgunKey) {
		t.Errorf("Authorization is not Basic api:<key>")
	}
	if req.Header.Get(mailgunKeyHdr) != "" || req.Header.Get(mailgunURLHdr) != "" {
		t.Errorf("a raw credential part was forwarded")
	}
	if ct := req.Header.Get("Content-Type"); ct != "application/x-www-form-urlencoded" {
		t.Errorf("Content-Type %q", ct)
	}
	form, err := url.ParseQuery(string(req.Body))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(form["to"], ",") != "ann@example.com,bob@example.com" {
		t.Errorf("to went out as %q, want one key per recipient", form["to"])
	}
	for k, v := range map[string]string{"o:tag": "welcome", "o:testmode": "yes", "h:Reply-To": "help@example.com", "from": "Desk <desk@mg.example.com>"} {
		if form.Get(k) != v {
			t.Errorf("%s went out as %q, want %q", k, form.Get(k), v)
		}
	}
}
