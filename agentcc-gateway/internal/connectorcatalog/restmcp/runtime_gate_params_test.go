package restmcp

import (
	"strings"
	"testing"
)

// paramSchema declares enum and pattern on query and path inputs.
const paramSchema = `{"type":"object","x-origin":"https://api.example.test","required":["id"],"additionalProperties":false,
 "properties":{
  "id":{"type":"string","pattern":"^(0|[1-9][0-9]*)$"},
  "order":{"type":"string","enum":["asc","desc"]},
  "limit":{"type":"integer","enum":[10,50]},
  "since":{"type":"string","pattern":"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
  "fields":{"type":"array","items":{"type":"string","enum":["id","name"]}},
  "tags":{"type":"array","items":{"type":"string","pattern":"^[a-z]+$"}},
  "fixed":{"type":"string","const":"v1","pattern":"^v[0-9]$"}
 }}`

func paramTool(t *testing.T) *Tool {
	t.Helper()
	tool := testTool(t, paramSchema)
	tool.method, tool.path, tool.pathParams = "GET", "/guilds/{id}", []string{"id"}
	return tool
}

// TestQueryAndPathArgumentsAreCheckedAgainstEnumAndPattern: a query or path
// argument outside its enum, or not matching its pattern, is refused before
// anything is placed, with the code, keyword and pointer of the body gate and
// no value.
func TestQueryAndPathArgumentsAreCheckedAgainstEnumAndPattern(t *testing.T) {
	tool := paramTool(t)
	for _, c := range []struct{ args, want string }{
		{`{"id":"12a9c3"}`, "pattern at /id"},
		{`{"id":"../a9c3"}`, "pattern at /id"},
		{`{"id":"12","order":"sideways-a9c3"}`, "enum at /order"},
		{`{"id":"12","order":["asc"]}`, "enum at /order"},
		{`{"id":"12","limit":11}`, "enum at /limit"},
		{`{"id":"12","since":"yesterday-a9c3"}`, "pattern at /since"},
		{`{"id":"12","since":["2026-01-01","x-a9c3"]}`, "pattern at /since/1"},
		{`{"id":"12","fields":["id","secret-a9c3"]}`, "enum at /fields/1"},
		{`{"id":"12","tags":["ok","NOT-a9c3"]}`, "pattern at /tags/1"},
	} {
		got, req := callArgs(t, tool, c.args)
		if got != c.want || req != nil {
			t.Errorf("%s: got %q, want %q", c.args, got, c.want)
		}
		if strings.Contains(got, "a9c3") {
			t.Errorf("%s: the refusal %q quotes the value", c.args, got)
		}
	}
	got, req := callArgs(t, tool, `{"id":"12","order":"desc","limit":50,"since":"2026-01-02","fields":["id","name"],"tags":["a","b"]}`)
	if got != "" || req == nil {
		t.Fatalf("a valid call was refused: %q", got)
	}
	if req.path != "/guilds/12" || encodeQuery(req.query) != "fields=id&fields=name&fixed=v1&limit=50&order=desc&since=2026-01-02&tags=a&tags=b" {
		t.Errorf("placed %s ? %s", req.path, encodeQuery(req.query))
	}
	// A number placed for a pattern-checked string is checked as the text sent.
	if got, _ := callArgs(t, tool, `{"id":12}`); got != "" {
		t.Errorf("a numeric id that matches the pattern was refused: %q", got)
	}
	if got, _ := callArgs(t, tool, `{"id":-12}`); got != "pattern at /id" {
		t.Errorf("a numeric id that does not match the pattern: %q", got)
	}
}

// TestQueryArgumentOutsideItsEnumIsRefusedBeforeAnythingIsSent: through the
// runtime, Mailgun's list_events with a severity outside its enum is an
// isError result with the gate's text and _meta, and no request reaches the
// vendor.
func TestQueryArgumentOutsideItsEnumIsRefusedBeforeAnythingIsSent(t *testing.T) {
	r, reqs := gateCall(t, "mailgun", "list_events", `{"domain_name":"mg.example.com","severity":"sideways-a9c3"}`)
	assertGateRefused(t, r, reqs, "list_events", "enum", "/severity", "sideways-a9c3")
	r, reqs = gateCall(t, "mailgun", "list_events", `{"domain_name":"mg.example.com","severity":"permanent"}`)
	if r.Error != nil || len(reqs) != 1 || !strings.Contains(reqs[0].Query, "severity=permanent") {
		t.Errorf("a severity in the enum was not sent: %s, %d requests", r.Raw, len(reqs))
	}
}
