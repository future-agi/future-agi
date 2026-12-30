package models

import (
	"encoding/json"
	"slices"
	"testing"
)

func TestFileLinkIsAWebAddress(t *testing.T) {
	for address, want := range map[string]string{
		"https://files.test/a.pdf":       "https://files.test/a.pdf",
		"HTTP://files.test/a.pdf?sig=1":  "HTTP://files.test/a.pdf?sig=1",
		"  https://files.test/a.pdf\n":   "https://files.test/a.pdf",
		"":                               "",
		"https:///a.pdf":                 "",
		"/a.pdf":                         "",
		"file:///etc/passwd":             "",
		"javascript:alert(1)":            "",
		"data:application/pdf;base64,QQ": "",
		"gs://bucket/a.pdf":              "",
		"https://files.test/\x00a.pdf":   "",
	} {
		if got := FileLink(address); got != want {
			t.Errorf("FileLink(%q) = %q, want %q", address, got, want)
		}
	}
}

func TestFileLinkMediaType(t *testing.T) {
	for _, tc := range []struct{ name, format, filename, link, want string }{
		{"what the part says", "Text/CSV", "a.pdf", "https://files.test/a.pdf", "text/csv"},
		{"the name of the file", "", "report.TXT", "https://files.test/a.pdf", "text/plain"},
		{"the link", "", "", "https://files.test/table.csv?sig=a.pdf#x.png", "text/csv"},
		{"the link, when the name says nothing", "", "report.v2", "https://files.test/a.html", "text/html"},
		{"an image", "", "", "https://files.test/scan.jpg", "image/jpeg"},
		{"a video page", "", "", "https://www.youtube.com/watch?v=a", "video/mp4"},
		{"nothing", "", "", "https://files.test/download?id=7", "application/pdf"},
	} {
		if got := FileLinkMediaType(tc.format, tc.filename, tc.link); got != tc.want {
			t.Errorf("%s: %q, want %q", tc.name, got, tc.want)
		}
	}
}

// The bound of a call's cost reads the same type as the provider is told.
func TestParsedContentNamesTheTypeOfAFileLink(t *testing.T) {
	for file, want := range map[string]string{
		`{"file_url":"https://files.test/a.mp4"}`:                         "video/mp4",
		`{"file_url":"https://files.test/a","filename":"a.mp3"}`:          "audio/mp3",
		`{"file_url":"https://files.test/a.pdf"}`:                         "application/pdf",
		`{"file_url":"https://files.test/a"}`:                             "",
		`{"file_data":"https://files.test/a.pdf"}`:                        "application/pdf",
		`{"file_data":"data:text/csv;base64,YSxi","filename":"data.pdf"}`: "text/csv",
	} {
		m := Message{Content: json.RawMessage(`[{"type":"file","file":` + file + `}]`)}
		if got := m.ParsedContent().Parts[0].MediaType; got != want {
			t.Errorf("%s: %q, want %q", file, got, want)
		}
	}
}

// A file_url that a route leaves out is named, and one that it sends is not.
func TestAFileLinkThatIsLeftOutIsNamed(t *testing.T) {
	const (
		link     = `[{"type":"text","text":"Read this."},{"type":"file","file":{"file_url":"https://files.test/a.pdf"}}]`
		noLink   = `[{"type":"text","text":"Read this."},{"type":"file","file":{"file_url":"file:///etc/passwd"}}]`
		data     = `[{"type":"text","text":"Read this."},{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi0="}}]`
		question = `{"role":"user","content":"Go on."}`
		calls    = `"tool_calls":[{"id":"call_1","type":"function","function":{"name":"f","arguments":"{}"}}]`
		custom   = `"tool_calls":[{"id":"call_1","type":"custom","custom":{"name":"f","input":"free text, no JSON"}}]`
	)
	claude, all := []ChatRoute{RouteMessages, RouteMiniMax}, []ChatRoute{RouteMessages, RouteMiniMax, RouteGemini}
	for _, tc := range []struct {
		name, messages string
		named          []ChatRoute // of the routes to Claude and to Gemini
	}{
		{"in a user message", `{"role":"user","content":` + link + `}`, nil},
		{"no web address", `{"role":"user","content":` + noLink + `}`, all},
		{"in the instructions", `{"role":"system","content":` + link + `},` + question, all},
		{"in later instructions", question + `,{"role":"system","content":` + link + `}`, claude},
		{"beside tool calls", question + `,{"role":"assistant","content":` + link + `,` + calls + `},{"role":"tool","tool_call_id":"call_1","content":"done"}`, all},
		{"beside a custom tool call", question + `,{"role":"assistant","content":` + link + `,` + custom + `},{"role":"tool","tool_call_id":"call_1","content":"done"}`, all},
		{"in a tool result", question + `,{"role":"assistant",` + calls + `},{"role":"tool","tool_call_id":"call_1","content":` + link + `}`, nil},
		{"file_data", `{"role":"user","content":` + data + `}`, nil},
	} {
		req := &ChatCompletionRequest{}
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[`+tc.messages+`]}`), req); err != nil {
			t.Fatal(err)
		}
		for _, route := range all {
			if got, want := slices.Contains(OmittedParams(route, req), "file"), slices.Contains(tc.named, route); got != want {
				t.Errorf("%s, %s: named %v, want %v", tc.name, route, got, want)
			}
		}
		for _, route := range []ChatRoute{RouteCohere, RouteAccount} { // they send no file
			if !slices.Contains(OmittedParams(route, req), "file") {
				t.Errorf("%s, %s: the file is not named", tc.name, route)
			}
		}
	}
}
