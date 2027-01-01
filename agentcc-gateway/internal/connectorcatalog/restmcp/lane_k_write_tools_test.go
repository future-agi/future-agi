package restmcp

import (
	"encoding/json"
	"net/url"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestLaneKWriteToolsSendBodiesAndNeverLeakContentToQuery(t *testing.T) {
	tests := []struct {
		app, origin, tool, args, path, contentType string
		form                                       bool
		body                                       map[string]any
	}{
		{"quickbooks", "https://quickbooks.api.intuit.com", "create_invoice",
			"{\"realmId\":\"123\",\"body\":{\"CustomerRef\":{\"value\":\"42\"},\"Line\":[{\"Amount\":10,\"DetailType\":\"SalesItemLineDetail\"}]}}",
			"/v3/company/123/invoice", "application/json", false,
			map[string]any{"CustomerRef": map[string]any{"value": "42"}, "Line": []any{map[string]any{"Amount": float64(10), "DetailType": "SalesItemLineDetail"}}}},
		{"quickbooks", "https://quickbooks.api.intuit.com", "create_customer",
			"{\"realmId\":\"123\",\"body\":{\"DisplayName\":\"Acme\",\"PrimaryEmailAddr\":{\"Address\":\"a@example.com\"}}}",
			"/v3/company/123/customer", "application/json", false,
			map[string]any{"DisplayName": "Acme", "PrimaryEmailAddr": map[string]any{"Address": "a@example.com"}}},
		{"zoho-crm", "https://www.zohoapis.com", "create_records",
			"{\"module_api_name\":\"Leads\",\"body\":{\"data\":[{\"Last_Name\":\"Acme\"}]}}",
			"/crm/v6/Leads", "application/json", false,
			map[string]any{"data": []any{map[string]any{"Last_Name": "Acme"}}}},
		{"zoho-crm", "https://www.zohoapis.com", "update_record",
			"{\"module_api_name\":\"Leads\",\"id\":\"7\",\"body\":{\"data\":[{\"Last_Name\":\"Updated\"}]}}",
			"/crm/v6/Leads/7", "application/json", false,
			map[string]any{"data": []any{map[string]any{"Last_Name": "Updated"}}}},
		{"zoho-desk", "https://desk.zoho.com", "create_ticket",
			"{\"body\":{\"subject\":\"Outage\",\"departmentId\":\"d1\",\"contactId\":\"c1\",\"description\":\"Details\",\"priority\":\"High\"}}",
			"/api/v1/tickets", "application/json", false,
			map[string]any{"subject": "Outage", "departmentId": "d1", "contactId": "c1", "description": "Details", "priority": "High"}},
		{"zoho-desk", "https://desk.zoho.com", "add_ticket_comment",
			"{\"ticketId\":\"t1\",\"body\":{\"content\":\"Replied\",\"isPublic\":true}}",
			"/api/v1/tickets/t1/comments", "application/json", false,
			map[string]any{"content": "Replied", "isPublic": true}},
		{"salesloft", "https://api.salesloft.com", "create_person",
			"{\"body\":{\"email_address\":\"a@example.com\",\"first_name\":\"Ann\",\"last_name\":\"Lee\",\"title\":\"VP\"}}",
			"/v2/people.json", "application/json", false,
			map[string]any{"email_address": "a@example.com", "first_name": "Ann", "last_name": "Lee", "title": "VP"}},
		{"salesloft", "https://api.salesloft.com", "add_person_to_cadence",
			"{\"body\":{\"person_id\":42,\"cadence_id\":9}}",
			"/v2/cadence_memberships.json", "application/json", false,
			map[string]any{"person_id": float64(42), "cadence_id": float64(9)}},
		{"outreach", "https://api.outreach.io", "create_prospect",
			"{\"data\":{\"type\":\"prospect\",\"attributes\":{\"email\":\"a@example.com\"}}}",
			"/api/v2/prospects", "application/vnd.api+json", false,
			map[string]any{"data": map[string]any{"type": "prospect", "attributes": map[string]any{"email": "a@example.com"}}}},
		{"reddit", "https://oauth.reddit.com", "submit_post",
			"{\"body\":{\"sr\":\"golang\",\"kind\":\"self\",\"title\":\"Hello\",\"text\":\"Body text\"}}",
			"/api/submit", "application/x-www-form-urlencoded", true,
			map[string]any{"sr": "golang", "kind": "self", "title": "Hello", "text": "Body text"}},
		{"reddit", "https://oauth.reddit.com", "add_comment",
			"{\"body\":{\"thing_id\":\"t3_abc\",\"text\":\"Reply\"}}",
			"/api/comment", "application/x-www-form-urlencoded", true,
			map[string]any{"thing_id": "t3_abc", "text": "Reply"}},
	}
	for _, tc := range tests {
		t.Run(tc.app+"/"+tc.tool, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{"ok": true}))
			app := compileOne(t, mustRepoCatalog(t), tc.app)
			rt := startRuntime(t, []*App{app}, map[string]string{tc.origin: fake.URL})
			body := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + tc.tool + `","arguments":` + tc.args + `}}`
			res := decodeCall(t, rt.post(t, "/"+tc.app+"/mcp", body, "MCP-Protocol-Version", "2025-11-25", "Authorization", "Bearer "+testToken))
			if res.IsError {
				t.Fatalf("call failed: %s", res.text())
			}
			reqs := fake.requests()
			if len(reqs) != 1 {
				t.Fatalf("got %d vendor requests, want 1", len(reqs))
			}
			req := reqs[0]
			if ((req.Method != "POST") && !(tc.tool == "update_record" && req.Method == "PUT")) || req.Path != tc.path || req.Query != "" {
				t.Fatalf("request shape %s %s?%s", req.Method, req.Path, req.Query)
			}
			if got := req.Header.Get("Content-Type"); got != tc.contentType {
				t.Fatalf("Content-Type %q, want %q", got, tc.contentType)
			}
			if tc.form {
				got, err := url.ParseQuery(string(req.Body))
				if err != nil {
					t.Fatal(err)
				}
				for key, want := range tc.body {
					if got.Get(key) != want.(string) {
						t.Fatalf("form %s=%q, want %v", key, got.Get(key), want)
					}
				}
			} else {
				var got map[string]any
				if err := json.Unmarshal(req.Body, &got); err != nil {
					t.Fatalf("body is not JSON: %v", err)
				}
				want, _ := json.Marshal(tc.body)
				gotBytes, _ := json.Marshal(got)
				if string(gotBytes) != string(want) {
					t.Fatalf("body %s, want %s", gotBytes, want)
				}
			}
		})
	}
}

func TestLaneKOutreachJSONAPIHeaders(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"data": []any{}}))
	app := compileOne(t, mustRepoCatalog(t), "outreach")
	rt := startRuntime(t, []*App{app}, map[string]string{"https://api.outreach.io": fake.URL})
	cases := []struct{ tool, args, method string }{
		{"create_prospect", `{"data":{"type":"prospect","attributes":{"email":"a@example.com"}}}`, "POST"},
		{"enroll_prospect_in_sequence", `{"data":{"type":"sequenceState","attributes":{"state":"pending"}}}`, "POST"},
		{"list_prospects", `{}`, "GET"},
		{"list_sequences", `{}`, "GET"},
	}
	for _, tc := range cases {
		body := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + tc.tool + `","arguments":` + tc.args + `}}`
		res := decodeCall(t, rt.post(t, "/outreach/mcp", body, "MCP-Protocol-Version", "2025-11-25", "Authorization", "Bearer "+testToken))
		if res.IsError {
			t.Fatalf("%s failed: %s", tc.tool, res.text())
		}
		reqs := fake.requests()
		req := reqs[len(reqs)-1]
		if req.Method != tc.method {
			t.Fatalf("%s method %s, want %s", tc.tool, req.Method, tc.method)
		}
		if got := req.Header.Get("Accept"); got != "application/vnd.api+json" {
			t.Fatalf("%s Accept %q", tc.tool, got)
		}
		if tc.method == "POST" && req.Header.Get("Content-Type") != "application/vnd.api+json" {
			t.Fatalf("%s Content-Type %q", tc.tool, req.Header.Get("Content-Type"))
		}
	}
}

func mustRepoCatalog(t *testing.T) *manifest.Catalog {
	t.Helper()
	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatal(err)
	}
	return cat.Records
}
