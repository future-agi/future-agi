package anthropic

import (
	"encoding/json"
	"fmt"
	"runtime"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Messages that become user messages for Anthropic go out as one, block for block, unless
// a cache mark or unknown content keeps them apart.
func TestTranslateRequest_UserTurnsInARow(t *testing.T) {
	const (
		mark   = `"cache_control":{"type":"ephemeral"}`
		result = `{"role":"tool","tool_call_id":"call_1","content":"sunny"}`

		picture = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
	)
	for name, c := range map[string]struct{ messages, want string }{
		"texts":                           {`{"role":"user","content":"a <b> & c"},{"role":"user","content":[{"type":"text","text":"d"},{"type":"text","text":"e"}]},{"role":"user","content":"f"}`, `[{"role":"user","content":[{"type":"text","text":"a \u003cb\u003e \u0026 c"},{"type":"text","text":"de"},{"type":"text","text":"f"}]}]`},
		"tool results":                    {result + `,{"role":"tool","tool_call_id":"call_2","content":[{"type":"text","text":"<noon>"}]},{"role":"tool","tool_call_id":"call_3","content":"no","is_error":true}`, `[{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"sunny"}]},{"type":"tool_result","tool_use_id":"call_2","content":[{"type":"text","text":"\u003cnoon\u003e"}]},{"type":"tool_result","tool_use_id":"call_3","content":[{"type":"text","text":"no"}],"is_error":true}]}]`},
		"a tool result after a user":      {`{"role":"user","content":"Hi"},` + result + `,{"role":"user","content":"Go on"}`, `[{"role":"user","content":[{"type":"text","text":"Hi"},{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"sunny"}]},{"type":"text","text":"Go on"}]}]`},
		"a mark between users":            {`{"role":"user","content":"a"},{"role":"user","content":[{"type":"text","text":"b",` + mark + `}]},{"role":"user","content":"c"},{"role":"user","content":"d"}`, `[{"role":"user","content":[{"type":"text","text":"a"}]},{"role":"user","content":[{"type":"text","text":"b","cache_control":{"type":"ephemeral"}}]},{"role":"user","content":[{"type":"text","text":"c"},{"type":"text","text":"d"}]}]`},
		"a mark and a tool result":        {`{"role":"user","content":[{"type":"text","text":"a",` + mark + `}]},` + result + `,{"role":"user","content":[{"type":"text","text":"b",` + mark + `}]}`, `[{"role":"user","content":[{"type":"text","text":"a","cache_control":{"type":"ephemeral"}},{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"sunny"}]},{"type":"text","text":"b","cache_control":{"type":"ephemeral"}}]}]`},
		"empty and null":                  {`{"role":"user","content":""},{"role":"user","content":null},{"role":"user","content":[]},{"role":"user","content":"a"},{"role":"user","content":null}`, `[{"role":"user","content":[{"type":"text"},{"type":"text","text":"a"}]}]`},
		"null and empty lists":            {`{"role":"user","content":null},{"role":"user","content":[]}`, `[{"role":"user","content":[]}]`},
		"content that is no list":         {`{"role":"user","content":"a"},{"role":"user","content":"b"},{"role":"user","content":{"a":1}},{"role":"user","content":"c"},{"role":"user","content":"d"}`, `[{"role":"user","content":[{"type":"text","text":"a"},{"type":"text","text":"b"}]},{"role":"user","content":{"a":1}},{"role":"user","content":[{"type":"text","text":"c"},{"type":"text","text":"d"}]}]`},
		"pictures and documents":          {`{"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,aGVsbG8="}}]},{"role":"user","content":[{"type":"file","file":{"file_url":"https://example.com/a.pdf?b&c"}},{"type":"text","text":"read"}]},{"role":"tool","tool_call_id":"call_1","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,` + picture + `"}}]}`, `[{"role":"user","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"aGVsbG8="}},{"type":"document","source":{"type":"url","url":"https://example.com/a.pdf?b\u0026c"}},{"type":"text","text":"read"},{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"` + picture + `"}}]}]}]`},
		"blocks in Anthropic's own form":  {`{"role":"user","content":[{"source":{"data":"aGVsbG8=","type":"base64","media_type":"application/pdf","more":1},"title":"T","type":"document","citations":{"enabled": true}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":[{"z": 1,"a":"<"}]}]},{"role":"user","content":"a"}`, `[{"role":"user","content":[{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"aGVsbG8="},"citations":{"enabled":true}},{"type":"tool_result","tool_use_id":"call_1","content":[{"z":1,"a":"\u003c"}]},{"type":"text","text":"a"}]}]`},
		"alone, a message stays as it is": {`{"role":"user","content":[{"source":{"data":"aGVsbG8=","type":"base64","media_type":"application/pdf","more":1},"title":"T","type":"document"}]},{"role":"assistant","content":"ok"},{"role":"system","content":"s"},{"role":"user","content":"a"}`, `[{"role":"user","content":[{"source":{"data":"aGVsbG8=","type":"base64","media_type":"application/pdf","more":1},"title":"T","type":"document"}]},{"role":"assistant","content":[{"type":"text","text":"ok"}]},{"role":"user","content":[{"type":"text","text":"a"}]}]`},
	} {
		t.Run(name, func(t *testing.T) {
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(`{"model":"claude-sonnet-4-5","messages":[`+c.messages+`]}`), &req); err != nil {
				t.Fatal(err)
			}
			ar, err := translateRequest(&req)
			if err != nil {
				t.Fatal(err)
			}
			if got, _ := json.Marshal(ar.Messages); string(got) != c.want {
				t.Errorf("got  %s\nwant %s", got, c.want)
			}
		})
	}
}

// A message is read once, however many are joined.
func TestTranslateRequest_ManyUserTurnsInARow(t *testing.T) {
	const n = 1_000
	for _, role := range []string{"user", "tool"} {
		req := &models.ChatCompletionRequest{Model: "claude-sonnet-4-5"}
		for i := range n {
			req.Messages = append(req.Messages, models.Message{Role: role, ToolCallID: fmt.Sprintf("call_%d", i), Content: json.RawMessage(fmt.Sprintf(`"%d"`, i))})
		}
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		ar, err := translateRequest(req)
		runtime.ReadMemStats(&after)
		var blocks []anthropicContentBlock
		if err != nil || len(ar.Messages) != 1 || json.Unmarshal(ar.Messages[0].Content, &blocks) != nil || len(blocks) != n {
			t.Fatalf("%s: %v, %d messages with %d blocks, want one with %d", role, err, len(ar.Messages), len(blocks), n)
		}
		for i, block := range blocks {
			if role == "user" && block.Text != fmt.Sprint(i) || role == "tool" && block.ToolUseID != fmt.Sprintf("call_%d", i) {
				t.Fatalf("%s: block %d is %+v", role, i, block)
			}
		}
		if used, limit := after.TotalAlloc-before.TotalAlloc, uint64(10_000*n); used > limit {
			t.Errorf("%d %s messages: %d bytes allocated, want at most %d", n, role, used, limit)
		}
	}
}
