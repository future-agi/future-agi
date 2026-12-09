package restmcp

import (
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
)

// The body schema gate: before anything is sent, a REST tool call's
// effective arguments are checked against the tool's whole inputSchema,
// recursively. A call that does not match is refused with
// "<tool> was not called: invalid_arguments: <keyword> at "<pointer>"" and
// _meta["com.futureagi/argument-error"], and no request reaches the vendor.
// A call that matches is sent exactly as it is sent today.

// gateMetaKey is the result _meta key that carries an argument refusal.
const gateMetaKey = "com.futureagi/argument-error"

// gateApp is one enabled REST app as the gate tests reach it: its vendor
// origin (replayed to a loopback fake) and the credential headers a call
// carries.
type gateApp struct {
	origin  string
	headers []string
}

var gateApps = map[string]gateApp{
	"mailjet": {origin: "https://api.mailjet.com", headers: []string{
		"X-Mailjet-API-Key", "mj-synthetic-key-0123456789", "X-Mailjet-Secret-Key", "mj-synthetic-secret-9876543210"}},
	"mailgun": {origin: mailgunUS, headers: []string{mailgunKeyHdr, mailgunKey, mailgunURLHdr, mailgunUS}},
	"activecampaign": {origin: "https://acme.api-us1.com", headers: []string{
		"Api-Token", "ac-synthetic-token-0123456789abcdef", "X-ActiveCampaign-URL", "https://acme.api-us1.com"}},
	"shopify": {origin: shopURL, headers: []string{"X-Shopify-Access-Token", shopToken, shopHeader, shopURL}},
}

var (
	gateOnce     sync.Once
	gateCompiled map[string]*App
	gateErr      error
)

// gateCatalog is the repository catalog's four enabled REST apps, compiled
// once.
func gateCatalog(t *testing.T) map[string]*App {
	t.Helper()
	gateOnce.Do(func() {
		cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
		if err != nil {
			gateErr = err
			return
		}
		apps, err := Compile(cat.Records)
		if err != nil {
			gateErr = err
			return
		}
		gateCompiled = map[string]*App{}
		for _, a := range apps {
			if _, ok := gateApps[a.ID]; ok {
				gateCompiled[a.ID] = a
			}
		}
	})
	if gateErr != nil {
		t.Fatalf("the catalog does not compile: %v", gateErr)
	}
	for id := range gateApps {
		if gateCompiled[id] == nil {
			t.Fatalf("the catalog has no %s app", id)
		}
	}
	return gateCompiled
}

// gateCall sends one tools/call whose params.arguments is the raw JSON args
// (written by hand, so it may hold a key twice) to a fresh runtime serving
// appID, with the vendor replayed to a loopback fake that keeps every
// request. It returns the reply and the requests the vendor got.
func gateCall(t *testing.T, appID, tool, args string) (rpcReply, []recorded) {
	t.Helper()
	app := gateCatalog(t)[appID]
	ga := gateApps[appID]
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"result": "accepted"}))
	rt := startRuntime(t, []*App{app}, map[string]string{ga.origin: fake.URL})
	msg := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + tool + `","arguments":` + args + `}}`
	headers := append([]string{"MCP-Protocol-Version", "2025-11-25"}, ga.headers...)
	r := rt.post(t, "/"+appID+"/mcp", msg, headers...)
	return r, fake.requests()
}

// assertGateRefused checks a refusal by the gate: an isError result with the
// exact text, the argument-error _meta, no vendor request, and none of the
// secrets (argument values, made-up key names) anywhere in the response.
func assertGateRefused(t *testing.T, r rpcReply, reqs []recorded, tool, keyword, pointer string, secrets ...string) {
	t.Helper()
	if r.Error != nil || r.Status != 200 {
		t.Errorf("tools/call answered HTTP %d, JSON-RPC error %+v; want an isError tool result", r.Status, r.Error)
		return
	}
	var res callResult
	if err := json.Unmarshal(r.Result, &res); err != nil {
		t.Errorf("result %s: %v", r.Result, err)
		return
	}
	if len(reqs) != 0 {
		t.Errorf("%d request(s) reached the vendor, want 0 (first body %q)", len(reqs), reqs[0].Body)
	}
	if !res.IsError {
		t.Errorf("the call was not refused: isError=false, text %q", res.text())
	}
	want := fmt.Sprintf("%s was not called: invalid_arguments: %s at %q", tool, keyword, pointer)
	if got := res.text(); got != want {
		t.Errorf("refusal text %q, want %q", got, want)
	}
	raw, ok := res.Meta[gateMetaKey]
	if !ok {
		t.Errorf("result _meta has no %q: %s", gateMetaKey, r.Result)
	} else {
		var meta map[string]any
		if err := json.Unmarshal(raw, &meta); err != nil {
			t.Errorf("_meta[%q] %s is not an object: %v", gateMetaKey, raw, err)
		} else {
			wantMeta := map[string]any{"code": "invalid_arguments", "keyword": keyword, "path": pointer}
			if len(meta) != len(wantMeta) {
				t.Errorf("_meta[%q] = %s, want exactly code, keyword and path", gateMetaKey, raw)
			}
			for k, v := range wantMeta {
				if meta[k] != v {
					t.Errorf("_meta[%q].%s = %v, want %q", gateMetaKey, k, meta[k], v)
				}
			}
		}
	}
	for _, s := range secrets {
		if strings.Contains(r.Raw, s) {
			t.Errorf("the response repeats the caller's %q: %s", s, r.Raw)
		}
	}
}

// gateMessage is one valid Mailjet message with distinctive values.
const gateMessage = `{"From":{"Email":"marker-from-7f3a@example.test","Name":"Marker Sender 7f3a"},` +
	`"To":[{"Email":"marker-to-7f3a@example.test","Name":"Marker Rcpt 7f3a"}],` +
	`"Subject":"marker-subject-7f3a","TextPart":"marker-text-7f3a"}`

// gateMessageMarkers are gateMessage's values.
var gateMessageMarkers = []string{"marker-from-7f3a@example.test", "Marker Sender 7f3a", "marker-to-7f3a@example.test",
	"Marker Rcpt 7f3a", "marker-subject-7f3a", "marker-text-7f3a"}

func withMarkers(extra ...string) []string {
	return append(append([]string(nil), gateMessageMarkers...), extra...)
}

// TestBodySchemaGateMailjetRefusesASecondMessage: Messages holds at most one
// message; a second one is refused at the array and nothing is sent.
func TestBodySchemaGateMailjetRefusesASecondMessage(t *testing.T) {
	second := `{"From":{"Email":"marker-from2-b81c@example.test"},"To":[{"Email":"marker-to2-b81c@example.test"}],` +
		`"Subject":"marker-subject2-b81c","TextPart":"marker-text2-b81c"}`
	r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+gateMessage+`,`+second+`]}}`)
	assertGateRefused(t, r, reqs, "send_email", "maxItems", "/body/Messages",
		withMarkers("marker-from2-b81c@example.test", "marker-to2-b81c@example.test", "marker-subject2-b81c", "marker-text2-b81c")...)
}

// TestBodySchemaGateMailjetRefusesHeaders: a message is a closed object;
// custom Headers are refused at the message, whose pointer names no
// caller-chosen key.
func TestBodySchemaGateMailjetRefusesHeaders(t *testing.T) {
	msg := strings.TrimSuffix(gateMessage, "}") + `,"Headers":{"X-Marker-Hdr-c42d":"marker-header-c42d"}}`
	r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
	assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body/Messages/0",
		withMarkers("Headers", "X-Marker-Hdr-c42d", "marker-header-c42d")...)
}

// TestBodySchemaGateMailjetRefusesAttachments: attachments are not part of
// the tool and are refused at the message.
func TestBodySchemaGateMailjetRefusesAttachments(t *testing.T) {
	msg := strings.TrimSuffix(gateMessage, "}") +
		`,"Attachments":[{"ContentType":"text/plain","Filename":"marker-file-d17e.txt","Base64Content":"bWFya2VyLWQxN2U="}]}`
	r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
	assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body/Messages/0",
		withMarkers("Attachments", "marker-file-d17e.txt", "bWFya2VyLWQxN2U=")...)
}

// TestBodySchemaGateShopifyQueryRefusesAnUndeclaredBodyField: the auto
// posture query tool (no approval) refuses a body member its schema does not
// declare, without naming it.
func TestBodySchemaGateShopifyQueryRefusesAnUndeclaredBodyField(t *testing.T) {
	r, reqs := gateCall(t, "shopify", shopQueryTl, `{"body":{"query":"{ shop { name } }","xMarkerField5e9b":"marker-value-5e9b"}}`)
	assertGateRefused(t, r, reqs, shopQueryTl, "additionalProperties", "/body", "xMarkerField5e9b", "marker-value-5e9b")
}

// TestBodySchemaGateRefusesNestedUndeclaredMembers: an undeclared member is
// refused at whatever depth, at the pointer of the closed object holding it.
func TestBodySchemaGateRefusesNestedUndeclaredMembers(t *testing.T) {
	t.Run("in Messages[0].From", func(t *testing.T) {
		msg := `{"From":{"Email":"marker-from-7f3a@example.test","Name":"Marker Sender 7f3a","xMarkerKey1a2b":"marker-v-1a2b"},` +
			`"To":[{"Email":"marker-to-7f3a@example.test","Name":"Marker Rcpt 7f3a"}],` +
			`"Subject":"marker-subject-7f3a","TextPart":"marker-text-7f3a"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body/Messages/0/From",
			withMarkers("xMarkerKey1a2b", "marker-v-1a2b")...)
	})
	t.Run("in Messages[0].To[0]", func(t *testing.T) {
		msg := `{"From":{"Email":"marker-from-7f3a@example.test","Name":"Marker Sender 7f3a"},` +
			`"To":[{"Email":"marker-to-7f3a@example.test","Name":"Marker Rcpt 7f3a","xMarkerKey3c4d":"marker-v-3c4d"}],` +
			`"Subject":"marker-subject-7f3a","TextPart":"marker-text-7f3a"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body/Messages/0/To/0",
			withMarkers("xMarkerKey3c4d", "marker-v-3c4d")...)
	})
	t.Run("in the Mailjet body", func(t *testing.T) {
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+gateMessage+`],"xMarkerKey5e6f":"marker-v-5e6f"}}`)
		assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body",
			withMarkers("xMarkerKey5e6f", "marker-v-5e6f")...)
	})
	t.Run("in the ActiveCampaign contact", func(t *testing.T) {
		r, reqs := gateCall(t, "activecampaign", "create_contact",
			`{"body":{"contact":{"email":"marker-ac-7a8b@example.test","xMarkerKey7a8b":"marker-v-7a8b"}}}`)
		assertGateRefused(t, r, reqs, "create_contact", "additionalProperties", "/body/contact",
			"marker-ac-7a8b@example.test", "xMarkerKey7a8b", "marker-v-7a8b")
	})
}

// TestBodySchemaGateRefusesDuplicateKeys: a member named twice in any object
// of the arguments, the arguments object itself included, is refused at the
// object's pointer: a vendor could read either copy.
func TestBodySchemaGateRefusesDuplicateKeys(t *testing.T) {
	t.Run("Messages twice in the body", func(t *testing.T) {
		other := `{"From":{"Email":"marker-from2-b81c@example.test"},"To":[{"Email":"marker-to2-b81c@example.test"}],` +
			`"Subject":"marker-subject2-b81c","TextPart":"marker-text2-b81c"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+gateMessage+`],"Messages":[`+other+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "duplicateKey", "/body",
			withMarkers("marker-from2-b81c@example.test", "marker-to2-b81c@example.test", "marker-subject2-b81c")...)
	})
	t.Run("Email twice in To[0]", func(t *testing.T) {
		msg := `{"From":{"Email":"marker-from-7f3a@example.test","Name":"Marker Sender 7f3a"},` +
			`"To":[{"Email":"marker-to-7f3a@example.test","Email":"marker-hidden-9d0e@example.test","Name":"Marker Rcpt 7f3a"}],` +
			`"Subject":"marker-subject-7f3a","TextPart":"marker-text-7f3a"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "duplicateKey", "/body/Messages/0/To/0",
			withMarkers("marker-hidden-9d0e@example.test")...)
	})
	t.Run("body twice in the arguments", func(t *testing.T) {
		other := `{"From":{"Email":"marker-from2-b81c@example.test"},"To":[{"Email":"marker-to2-b81c@example.test"}],` +
			`"Subject":"marker-subject2-b81c","TextPart":"marker-text2-b81c"}`
		r, reqs := gateCall(t, "mailjet", "send_email",
			`{"body":{"Messages":[`+gateMessage+`]},"body":{"Messages":[`+other+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "duplicateKey", "",
			withMarkers("marker-from2-b81c@example.test", "marker-to2-b81c@example.test", "marker-subject2-b81c")...)
	})
	t.Run("a variable twice in Shopify variables", func(t *testing.T) {
		r, reqs := gateCall(t, "shopify", shopQueryTl,
			`{"body":{"query":"query($n: Int!) { products(first: $n) { edges { node { id } } } }","variables":{"n":1,"n":2,"xMarkerVar0f1e":"marker-v-0f1e"}}}`)
		assertGateRefused(t, r, reqs, shopQueryTl, "duplicateKey", "/body/variables", "xMarkerVar0f1e", "marker-v-0f1e")
	})
	t.Run("a field twice in the Mailgun form body", func(t *testing.T) {
		r, reqs := gateCall(t, "mailgun", "send_message",
			`{"domain_name":"mg.example.test","body":{"from":"marker-mgfrom-2b3c@example.test","to":["marker-mgto-2b3c@example.test"],`+
				`"subject":"marker-mgsubj-2b3c","text":"marker-mgtext-2b3c","subject":"marker-mgsubj2-2b3c"}}`)
		assertGateRefused(t, r, reqs, "send_message", "duplicateKey", "/body",
			"marker-mgfrom-2b3c@example.test", "marker-mgto-2b3c@example.test", "marker-mgsubj-2b3c", "marker-mgtext-2b3c", "marker-mgsubj2-2b3c")
	})
}

// TestBodySchemaGateFormBodyRefusals: a form body is checked against its
// schema like any other: an undeclared field, and a body that gives neither
// text nor html (anyOf; a null field counts as absent, as it is not sent).
func TestBodySchemaGateFormBodyRefusals(t *testing.T) {
	mg := []string{"marker-mgfrom-4d5e@example.test", "marker-mgto-4d5e@example.test", "marker-mgsubj-4d5e", "mg-domain-4d5e.example.test"}
	head := `{"domain_name":"mg-domain-4d5e.example.test","body":{"from":"marker-mgfrom-4d5e@example.test",` +
		`"to":["marker-mgto-4d5e@example.test"],"subject":"marker-mgsubj-4d5e"`
	t.Run("an undeclared field", func(t *testing.T) {
		r, reqs := gateCall(t, "mailgun", "send_message", head+`,"text":"marker-mgtext-4d5e","xMarkerField6f7a":"marker-v-6f7a"}}`)
		assertGateRefused(t, r, reqs, "send_message", "additionalProperties", "/body",
			append(mg, "marker-mgtext-4d5e", "xMarkerField6f7a", "marker-v-6f7a")...)
	})
	t.Run("neither text nor html", func(t *testing.T) {
		r, reqs := gateCall(t, "mailgun", "send_message", head+`}}`)
		assertGateRefused(t, r, reqs, "send_message", "anyOf", "/body", mg...)
	})
	t.Run("text null and no html", func(t *testing.T) {
		r, reqs := gateCall(t, "mailgun", "send_message", head+`,"text":null}}`)
		assertGateRefused(t, r, reqs, "send_message", "anyOf", "/body", mg...)
	})
}

// TestBodySchemaGateRefusesOtherKeywords: type, required and maxLength (in
// code points) deep in the body.
func TestBodySchemaGateRefusesOtherKeywords(t *testing.T) {
	t.Run("SandboxMode is not a boolean", func(t *testing.T) {
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"SandboxMode":"marker-sbx-8b9c","Messages":[`+gateMessage+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "type", "/body/SandboxMode", withMarkers("marker-sbx-8b9c")...)
	})
	t.Run("Messages is not an array", func(t *testing.T) {
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":`+gateMessage+`}}`)
		assertGateRefused(t, r, reqs, "send_email", "type", "/body/Messages", withMarkers()...)
	})
	t.Run("a message without From", func(t *testing.T) {
		msg := `{"To":[{"Email":"marker-to-7f3a@example.test","Name":"Marker Rcpt 7f3a"}],` +
			`"Subject":"marker-subject-7f3a","TextPart":"marker-text-7f3a"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "required", "/body/Messages/0", withMarkers()...)
	})
	t.Run("a To Email that is a number", func(t *testing.T) {
		msg := `{"From":{"Email":"marker-from-7f3a@example.test"},"To":[{"Email":731964}],` +
			`"Subject":"marker-subject-7f3a","TextPart":"marker-text-7f3a"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "type", "/body/Messages/0/To/0/Email",
			"marker-from-7f3a@example.test", "731964", "marker-subject-7f3a", "marker-text-7f3a")
	})
	t.Run("a Subject of 256 code points", func(t *testing.T) {
		subject := "marker-subj-ae01" + strings.Repeat("é", 256-len("marker-subj-ae01"))
		msg := `{"From":{"Email":"marker-from-7f3a@example.test"},"To":[{"Email":"marker-to-7f3a@example.test"}],` +
			`"Subject":"` + subject + `","TextPart":"marker-text-7f3a"}`
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
		assertGateRefused(t, r, reqs, "send_email", "maxLength", "/body/Messages/0/Subject",
			"marker-subj-ae01", "marker-from-7f3a@example.test", "marker-to-7f3a@example.test", "marker-text-7f3a")
	})
	t.Run("an ActiveCampaign contact that is an array", func(t *testing.T) {
		r, reqs := gateCall(t, "activecampaign", "create_contact", `{"body":{"contact":["marker-ac-b2c3@example.test"]}}`)
		assertGateRefused(t, r, reqs, "create_contact", "type", "/body/contact", "marker-ac-b2c3@example.test")
	})
}

// TestBodySchemaGateRefusesDeepNesting: arguments nested deeper than 64
// levels are refused with keyword depth, even inside an open object
// (Shopify variables accept any member).
func TestBodySchemaGateRefusesDeepNesting(t *testing.T) {
	deep := strings.Repeat("[", 100) + `"marker-deep-c4d5"` + strings.Repeat("]", 100)
	args := `{"body":{"query":"query($v: JSON) { shop { name } }","variables":{"xMarkerVarC4d5":` + deep + `}}}`
	r, reqs := gateCall(t, "shopify", shopQueryTl, args)
	if len(reqs) != 0 {
		t.Errorf("%d request(s) reached the vendor, want 0", len(reqs))
	}
	var res callResult
	if r.Error != nil || json.Unmarshal(r.Result, &res) != nil {
		t.Fatalf("tools/call answered %s", r.Raw)
	}
	if !res.IsError {
		t.Errorf("the call was not refused: %q", res.text())
	}
	var meta map[string]any
	_ = json.Unmarshal(res.Meta[gateMetaKey], &meta)
	path, _ := meta["path"].(string)
	switch path {
	case "", "/body", "/body/variables":
	default:
		t.Errorf("_meta path %q names more than the declared members", path)
	}
	if meta["code"] != "invalid_arguments" || meta["keyword"] != "depth" {
		t.Errorf("_meta[%q] = %v, want code invalid_arguments and keyword depth", gateMetaKey, meta)
	}
	want := fmt.Sprintf("%s was not called: invalid_arguments: depth at %q", shopQueryTl, path)
	if got := res.text(); got != want {
		t.Errorf("refusal text %q, want %q", got, want)
	}
	for _, s := range []string{"marker-deep-c4d5", "xMarkerVarC4d5"} {
		if strings.Contains(r.Raw, s) {
			t.Errorf("the response repeats the caller's %q", s)
		}
	}
}

// TestBodySchemaGateValidCallsAreSentUnchanged: a call that matches its
// schema is sent exactly as today: one request, the same method, path, query,
// Content-Type and body bytes.
func TestBodySchemaGateValidCallsAreSentUnchanged(t *testing.T) {
	cases := []struct {
		name, app, tool, args      string
		method, path, query, ctype string
		body                       string
	}{
		{
			name: "mailjet send_email with one message", app: "mailjet", tool: "send_email",
			args: `{"body":{ "SandboxMode" : true , "Messages":[ {"From":{"Email":"desk@example.test","Name":"Desk"},` +
				`"To":[{"Email":"ann@example.test"},{"Email":"bob@example.test","Name":"Bob"}],"Cc":[],` +
				`"Subject":"Hi <there> & welcome","TextPart":"Hello","HTMLPart":"<p>Hello</p>"} ]}}`,
			method: "POST", path: "/v3.1/send", ctype: "application/json",
			body: `{"SandboxMode":true,"Messages":[{"From":{"Email":"desk@example.test","Name":"Desk"},` +
				`"To":[{"Email":"ann@example.test"},{"Email":"bob@example.test","Name":"Bob"}],"Cc":[],` +
				`"Subject":"Hi <there> & welcome","TextPart":"Hello","HTMLPart":"<p>Hello</p>"}]}`,
		},
		{
			name: "mailjet send_email with a Subject of 255 code points", app: "mailjet", tool: "send_email",
			args: `{"body":{"Messages":[{"From":{"Email":"desk@example.test"},"To":[{"Email":"ann@example.test"}],` +
				`"Subject":"` + strings.Repeat("é", 255) + `","TextPart":"Hello"}]}}`,
			method: "POST", path: "/v3.1/send", ctype: "application/json",
			body: `{"Messages":[{"From":{"Email":"desk@example.test"},"To":[{"Email":"ann@example.test"}],` +
				`"Subject":"` + strings.Repeat("é", 255) + `","TextPart":"Hello"}]}`,
		},
		{
			name: "mailgun send_message as a form, a null field left out", app: "mailgun", tool: "send_message",
			args: `{"domain_name":"mg.example.test","body":{"from":"Desk <desk@mg.example.test>","to":["ann@example.test","bob@example.test"],` +
				`"subject":"Hello there","text":"Hi & bye","tag":["welcome"],"testmode":true,"reply_to":"help@example.test","cc":null}}`,
			method: "POST", path: "/v3/mg.example.test/messages", ctype: "application/x-www-form-urlencoded",
			body: "from=Desk+%3Cdesk%40mg.example.test%3E&h%3AReply-To=help%40example.test&o%3Atag=welcome&o%3Atestmode=yes" +
				"&subject=Hello+there&text=Hi+%26+bye&to=ann%40example.test&to=bob%40example.test",
		},
		{
			name: "mailgun send_message with html only", app: "mailgun", tool: "send_message",
			args:   `{"domain_name":"mg.example.test","body":{"from":"desk@mg.example.test","to":["ann@example.test"],"subject":"S","text":null,"html":"<b>x</b>"}}`,
			method: "POST", path: "/v3/mg.example.test/messages", ctype: "application/x-www-form-urlencoded",
			body: "from=desk%40mg.example.test&html=%3Cb%3Ex%3C%2Fb%3E&subject=S&to=ann%40example.test",
		},
		{
			name: "activecampaign create_contact", app: "activecampaign", tool: "create_contact",
			args:   `{"body":{"contact":{ "email":"ann@example.test", "firstName":"Ann", "lastName":"Lee <AL>" }}}`,
			method: "POST", path: "/api/3/contacts", ctype: "application/json",
			body: `{"contact":{"email":"ann@example.test","firstName":"Ann","lastName":"Lee <AL>"}}`,
		},
		{
			name: "activecampaign create_contact with a null email", app: "activecampaign", tool: "create_contact",
			args:   `{"body":{"contact":{"email":null}}}`,
			method: "POST", path: "/api/3/contacts", ctype: "application/json",
			body: `{"contact":{"email":null}}`,
		},
		{
			name: "shopify shopify_graphql_query with variables", app: "shopify", tool: shopQueryTl,
			args:   `{"body":{ "variables" : { "n" : 3, "after": null }, "query":"query($n: Int!) { products(first: $n) { edges { node { id } } } }"}}`,
			method: "POST", path: shopGraphQL, ctype: "application/json",
			body: `{"query":"query($n: Int!) { products(first: $n) { edges { node { id } } } }","variables":{"n":3,"after":null}}`,
		},
		{
			name: "shopify shopify_graphql_query, the verify query", app: "shopify", tool: shopQueryTl,
			args:   `{"body":{"query":"{ shop { name } }"}}`,
			method: "POST", path: shopGraphQL, ctype: "application/json",
			body: `{"query":"{ shop { name } }"}`,
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			r, reqs := gateCall(t, c.app, c.tool, c.args)
			res := decodeCall(t, r)
			if res.IsError {
				t.Fatalf("a valid call was refused: %s", res.text())
			}
			if _, ok := res.Meta[gateMetaKey]; ok {
				t.Errorf("a valid call carries _meta[%q]", gateMetaKey)
			}
			if len(reqs) != 1 {
				t.Fatalf("%d requests reached the vendor, want 1", len(reqs))
			}
			got := reqs[0]
			if got.Method != c.method || got.Path != c.path || got.Query != c.query {
				t.Errorf("request %s %s?%s, want %s %s?%s", got.Method, got.Path, got.Query, c.method, c.path, c.query)
			}
			if ct := got.Header.Get("Content-Type"); ct != c.ctype {
				t.Errorf("Content-Type %q, want %q", ct, c.ctype)
			}
			if string(got.Body) != c.body {
				t.Errorf("body went out as\n%s\nwant\n%s", got.Body, c.body)
			}
		})
	}
}

// TestBodySchemaGateKeepsTopLevelArgumentMessages: the refusals buildRequest
// gives today for top-level arguments are unchanged.
func TestBodySchemaGateKeepsTopLevelArgumentMessages(t *testing.T) {
	t.Run("unknown argument", func(t *testing.T) {
		r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+gateMessage+`]},"extra":"x"}`)
		res := decodeCall(t, r)
		if !res.IsError || len(reqs) != 0 || !strings.Contains(res.text(), "unknown argument") {
			t.Errorf("isError=%v, %d requests, text %q; want the unknown argument refusal", res.IsError, len(reqs), res.text())
		}
	})
	t.Run("missing required argument", func(t *testing.T) {
		r, reqs := gateCall(t, "mailjet", "send_email", `{}`)
		res := decodeCall(t, r)
		if !res.IsError || len(reqs) != 0 || res.text() != `send_email was not called: missing required argument "body"` {
			t.Errorf("isError=%v, %d requests, text %q; want the missing required argument refusal", res.IsError, len(reqs), res.text())
		}
	})
}
