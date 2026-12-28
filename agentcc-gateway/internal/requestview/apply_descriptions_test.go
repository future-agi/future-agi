package requestview

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// maskTools replaces ssn in the descriptions a view holds: a tool's own, and,
// where its parameters hold one, theirs.
func maskTools(req *models.ChatCompletionRequest) {
	tools := slices.Clone(req.Tools)
	for i := range tools {
		fn := &tools[i].Function
		fn.Description = strings.ReplaceAll(fn.Description, "ssn", "***")
		if strings.Contains(string(fn.Parameters), "ssn") {
			fn.Parameters = json.RawMessage(strings.ReplaceAll(string(fn.Parameters), "ssn", "***"))
		}
	}
	req.Tools = tools
}

const describedParams = `{ "type":"object", "properties":{"a":{"description":"an ssn <b>"}} }`

var describedBodies = map[string]struct {
	view func([]byte) *View
	body string
}{
	"messages":  {Anthropic, `{ "mcp_servers":[{"name":"m","url":"u"}], "tools":[{"type":"web_search_20250305","name":"web_search"},{"type":"mcp_toolset","mcp_server_name":"m"},{"name":"f","description":"an ssn","input_schema":` + describedParams + `}], "messages":[{"role":"user","content":"TEXT"}]}`},
	"responses": {Responses, `{"tools":[{"type":"mcp","server_label":"m"},{"type":"web_search"},{"type":"function","name":"f","description":"an ssn","parameters":` + describedParams + `},{"type":"custom","name":"c","description":"ssn"}],"input":"TEXT"}`},
	"gemini": {func(b []byte) *View { return Gemini(b, "m", false) },
		`{"tools":[{"googleSearch":{}},{"functionDeclarations":[{"name":"f","description":"an ssn","parameters":` + describedParams + `},{"name":"g","parametersJsonSchema":` + describedParams + `}]}],"contents":[{"role":"user","parts":[{"text":"TEXT"}]}]}`},
	"gemini, one tool and one declaration": {func(b []byte) *View { return Gemini(b, "m", false) },
		`{"tools":{"function_declarations":{"name":"f","description":"an ssn"}},"contents":{"parts":{"text":"TEXT"}}}`},
	"assistants": {Assistant, `{"tools":[{"type":"code_interpreter"},{"type":"function","function":{"name":"f","description":"an ssn","parameters":` + describedParams + `}}],"instructions":"TEXT"}`},
}

// The rewritten descriptions are the only thing that changes in the body, on
// their own and beside a rewritten message, and are written once.
func TestApplyChecks_WritesDescriptions(t *testing.T) {
	for name, tc := range describedBodies {
		for _, text := range []string{"hello", "my ssn"} {
			t.Run(name+"/"+text, func(t *testing.T) {
				body := strings.Replace(tc.body, "TEXT", text, 1)
				v := tc.view([]byte(body))
				req := readOK(t, v)
				if text == "my ssn" {
					last := len(req.Messages) - 1
					req.Messages[last].Content = json.RawMessage(`"my ***"`)
				}
				maskTools(req)
				if err := v.ApplyChecks(); err != nil || v.UnwrittenDescriptions() != nil {
					t.Fatalf("ApplyChecks: %v, unwritten %v", err, v.UnwrittenDescriptions())
				}
				compact := func(s string) string {
					var out strings.Builder
					dec := json.NewDecoder(strings.NewReader(s))
					for {
						tok, err := dec.Token()
						if err != nil {
							return out.String()
						}
						b, _ := json.Marshal(tok)
						out.Write(append(b, ' '))
					}
				}
				got := string(v.Body())
				if want := strings.ReplaceAll(body, "ssn", "***"); compact(got) != compact(want) {
					t.Errorf("body\n got %s\nwant %s", got, want)
				}
				if strings.Contains(body, describedParams) && !strings.Contains(got, strings.ReplaceAll(describedParams, "ssn", "***")) {
					t.Errorf("the parameters' other bytes changed: %s", got)
				}
				if before, after := writtenTexts(v); len(before) == 0 || !slices.Equal(after, strings.Split(strings.ReplaceAll(strings.Join(before, "\x00"), "ssn", "***"), "\x00")) {
					t.Errorf("written descriptions %q, before %q", after, before)
				}
				if err := v.ApplyChecks(); err != nil || string(v.Body()) != got {
					t.Errorf("a second ApplyChecks: %v, %s", err, v.Body())
				}
				described := slices.IndexFunc(req.Tools, func(t models.Tool) bool { return t.Function.Description != "" })
				req.Tools[described].Function.Description = "again"
				if err := v.ApplyChecks(); err != nil || !strings.Contains(string(v.Body()), `"description":"again"`) {
					t.Errorf("a later rewrite: %v, %s", err, v.Body())
				}
			})
		}
	}
}

// A description that cannot be written stays as it was, in the body and in what
// the next check reads, and is named. The request is not refused, and a
// message's rewrite is still written.
func TestApplyChecks_NamesTheDescriptionsItCannotWrite(t *testing.T) {
	v := Responses([]byte(`{"tools":[{"type":"web_search"},{"type":"function","name":"f","description":"an ssn","parameters":{}}],"input":"my ssn"}`))
	req := readOK(t, v)
	req.Messages[0].Content = json.RawMessage(`"my ***"`)
	maskTools(req)
	req.Tools[1].Function.Parameters = json.RawMessage(`[]`) // not an object
	if err := v.ApplyChecks(); err != nil {
		t.Fatalf("ApplyChecks: %v", err)
	}
	if before, after := v.WrittenDescriptions(); before != nil || after != nil {
		t.Errorf("written descriptions %v, before %v, want none", after, before)
	}
	if got := v.UnwrittenDescriptions(); !slices.Equal(got, []int{1}) {
		t.Errorf("unwritten %v, want the second tool", got)
	}
	if got := string(v.Body()); !strings.Contains(got, `"input":"my ***"`) || !strings.Contains(got, `"description":"an ssn","parameters":{}`) {
		t.Errorf("body %s", got)
	}
	if fn := req.Tools[1].Function; fn.Description != "an ssn" || string(fn.Parameters) != `{}` {
		t.Errorf("the next check reads %q, %s", fn.Description, fn.Parameters)
	}
	if err := v.ApplyChecks(); err != nil || v.UnwrittenDescriptions() != nil {
		t.Errorf("a second ApplyChecks: %v, unwritten %v", err, v.UnwrittenDescriptions())
	}
}

// A tool whose definition the body, read again, does not hold as the checks left
// it is not written: the body stays, and a check that still reads the list of
// tools from before is not disturbed.
func TestApplyChecks_ComparesTheToolsItWrote(t *testing.T) {
	for name, change := range map[string]func(*models.ToolFunction){
		"another name":         func(fn *models.ToolFunction) { fn.Name = "g" },
		"other JSON is read":   func(fn *models.ToolFunction) { fn.Parameters = json.RawMessage(`{"a":1} `) },
		"JSON of another type": func(fn *models.ToolFunction) { fn.Parameters = json.RawMessage(`[]`) },
	} {
		const body = `{"tools":[{"type":"function","name":"f","description":"an ssn","parameters":{}}],"input":"hi"}`
		v := Responses([]byte(body))
		req := readOK(t, v)
		maskTools(req)
		change(&req.Tools[0].Function)
		read := req.Tools
		was := read[0].Function
		if err := v.ApplyChecks(); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if string(v.Body()) != body || !slices.Equal(v.UnwrittenDescriptions(), []int{0}) || req.Tools[0].Function.Description != "an ssn" {
			t.Errorf("%s: body %s, unwritten %v, the next check reads %q", name, v.Body(), v.UnwrittenDescriptions(), req.Tools[0].Function.Description)
		}
		if now := read[0].Function; now.Description != was.Description || string(now.Parameters) != string(was.Parameters) {
			t.Errorf("%s: a list that a late check reads was written into: %q, want %q", name, now.Description, was.Description)
		}
	}
}

// writtenTexts is WrittenDescriptions as texts.
func writtenTexts(v *View) (before, after []string) {
	b, a := v.WrittenDescriptions()
	for i := range b {
		before = append(before, b[i].Description, string(b[i].Parameters))
		after = append(after, a[i].Description, string(a[i].Parameters))
	}
	return before, after
}

// The descriptions that left the body stay known when a later check rewrites a
// message.
func TestApplyChecks_AMessageRewriteKeepsTheWrittenDescriptions(t *testing.T) {
	for name, tc := range describedBodies {
		v := tc.view([]byte(strings.ReplaceAll(tc.body, "TEXT", "my word")))
		req := readOK(t, v)
		maskTools(req)
		if err := v.ApplyChecks(); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		before, after := writtenTexts(v)
		req.Messages[len(req.Messages)-1].Content = json.RawMessage(`"my ***"`)
		if err := v.ApplyChecks(); err != nil || !strings.Contains(string(v.Body()), "my ***") {
			t.Fatalf("%s: %v, body %s", name, err, v.Body())
		}
		if b, a := writtenTexts(v); len(b) == 0 || !slices.Equal(b, before) || !slices.Equal(a, after) {
			t.Errorf("%s: written descriptions %q to %q, want %q to %q", name, b, a, before, after)
		}
	}
}

// A countTokens body's JSON Schema is no part of the request that every check
// reads. A check that rewrites requests gets it beside it.
func TestGeminiCountTokens_KeepsJSONSchemaApart(t *testing.T) {
	const tools = `"tools":[{"functionDeclarations":[{"name":"f","parametersJsonSchema":{"title":"x"}}]}]`
	for name, tc := range map[string]struct {
		v interface {
			models.PassThroughRequest
			SentFields() models.SentFields
		}
		read string
		sent int
	}{
		"generateContent":     {Gemini([]byte(`{`+tools+`}`), "m", false), `{"title":"x"}`, 0},
		"countTokens":         {GeminiCountTokens([]byte(`{`+tools+`}`), "m"), "", 1},
		"countTokens, nested": {GeminiCountTokens([]byte(`{"generateContentRequest":{`+tools+`}}`), "m"), "", 1},
	} {
		req, reason := tc.v.ChatRequest(context.Background())
		if reason != "" || len(req.Tools) != 1 || string(req.Tools[0].Function.Parameters) != tc.read {
			t.Errorf("%s: %q, tools %+v, want the parameters %q", name, reason, req.Tools, tc.read)
		}
		if got := tc.v.SentFields().Others; len(got) != tc.sent || tc.sent == 1 && string(got[0]) != `{"title":"x"}` {
			t.Errorf("%s: beside it %s", name, got)
		}
	}
}
