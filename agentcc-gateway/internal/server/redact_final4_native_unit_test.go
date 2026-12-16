package server

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func TestRedactFinal4NativeJSONTopLevelType(t *testing.T) {
	for data, want := range map[string]string{
		`{"type":"message","content":[]}`:                     "message",
		` {"id":"x", "type" : "ping"}`:                        "",
		`{"id":"x","type":"ping"}`:                            "ping",
		`{"content":[{"type":"text"}],"type":"message"}`:      "message",
		`{"type":"error","TYPE":"message"}`:                   "",
		`{"type":"error","type":"message"}`:                   "",
		"{\"\\u0074ype\":\"message\"}":                        "",
		"{\"type\":\"\\u006dessage\"}":                        "",
		`["type","message"]`:                                  "",
		`{"type":"message"`:                                   "",
		`{"a":{"type":"x"},"b":"\"type\":\"y\"","type":"ok"}`: "ok",
	} {
		if got := jsonTopLevelType([]byte(data)); got != want {
			t.Errorf("jsonTopLevelType(%s) = %q, want %q", data, got, want)
		}
	}
}

// Every string outside the output is redacted in place, keys included; the
// output, numbers, spacing and the event's other bytes are kept.
func TestRedactFinal4NativeRedactEventOutsideOutput(t *testing.T) {
	const cred = "https://u:SYNTHPASS@provider.invalid/x"
	output := func(path []string) bool { return len(path) >= 1 && path[0] == "keep" }
	raw := "event: x\r\n: c " + cred + "\r\ndata: { \"keep\" : {\"" + cred + "\": [\"" + cred + "\", 1]}, \"" + cred + "\": [\"a\\\"" + cred + "\", -1.5e3, true, null] }\r\nid: " + cred + "\r\n\r\n"
	got := string(redactEventOutsideOutput(streaming.Event{Raw: []byte(raw), Name: "x"}, output).Raw)
	want := "event: x\r\n: c https://u:REDACTED@provider.invalid/x\r\ndata: { \"keep\" : {\"" + cred + "\": [\"" + cred + "\", 1]}, \"https://u:REDACTED@provider.invalid/x\": [\"a\\\"https://u:REDACTED@provider.invalid/x\", -1.5e3, true, null] }\r\nid: https://u:REDACTED@provider.invalid/x\r\n\r\n"
	if got != want {
		t.Errorf("got  %q\nwant %q", got, want)
	}
	// No data line, two data lines, data that is not JSON: redacted whole.
	for _, raw := range []string{
		": " + cred + "\n\n",
		"data: {\"keep\":\"" + cred + "\",\ndata: \"x\":1}\n\n",
		"data: {\"keep\":\"" + cred + "\"\n\n",
	} {
		got := string(redactEventOutsideOutput(streaming.Event{Raw: []byte(raw)}, output).Raw)
		if want := string(streaming.RedactEvent(streaming.Event{Raw: []byte(raw)}).Raw); got != want || strings.Contains(got, "SYNTH") {
			t.Errorf("%q: got %q, want %q", raw, got, want)
		}
	}
	clean := "data: {\"a\":\"https://provider.invalid/x\"}\n\n"
	if got := string(redactEventOutsideOutput(streaming.Event{Raw: []byte(clean)}, output).Raw); got != clean {
		t.Errorf("clean event changed: %q", got)
	}
}
