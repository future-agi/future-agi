package requestview

import (
	"context"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The request's settings are told apart from the content that no message holds,
// however the client spaces the body.
func TestSentFields_SettingsAreMarked(t *testing.T) {
	for name, tc := range map[string]struct {
		view interface {
			models.PassThroughRequest
			SentFields() models.SentFields
		}
		settings, contents []string
	}{
		"messages": {
			Anthropic([]byte(`{"metadata":  {"user_id":"u"}  ,"messages":[{"role":"user","content":"hi"}]}`)),
			[]string{`{"user_id":"u"}`}, nil,
		},
		"messages with no metadata": {
			Anthropic([]byte(`{"messages":[{"role":"user","content":"hi"}]}`)),
			nil, nil,
		},
		"responses": {
			Responses([]byte(`{"metadata":{"a":"b"},"input":[{"type":"mcp_approval_request","arguments":  {"to":"a"} },{"type":"mcp_list_tools","tools":[],"error":  "no" }]}`)),
			nil, []string{`{"to":"a"}`, `"no"`},
		},
		"generateContent": {
			Gemini([]byte(`{"labels":{"a":"b"},"contents":[{"role":"model","parts":[{"executableCode":{"code":  "run()"}},{"text":  "why","thought":true}]}],"tools":[{"googleSearch":{}}],"generationConfig":{"speechConfig":{"x":"y"}}}`), "m", false),
			[]string{`true`, `{"x":"y"}`, `{"a":"b"}`, `{}`}, []string{`"run()"`, `"why"`},
		},
	} {
		if _, reason := tc.view.ChatRequest(context.Background()); reason != "" {
			t.Fatalf("%s: not read: %s", name, reason)
		}
		var settings, contents []string
		for _, raw := range tc.view.SentFields().Others {
			switch text := strings.TrimSpace(string(raw)); {
			case text == "": // a field the body does not have
			case IsSetting(raw):
				settings = append(settings, text)
			default:
				contents = append(contents, text)
			}
		}
		if !slices.Equal(settings, tc.settings) || !slices.Equal(contents, tc.contents) {
			t.Errorf("%s: settings %q, contents %q, want %q and %q", name, settings, contents, tc.settings, tc.contents)
		}
	}
}
