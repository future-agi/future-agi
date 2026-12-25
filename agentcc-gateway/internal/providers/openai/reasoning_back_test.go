package openai

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DeepSeek refuses a request with tools when an earlier assistant turn has no
// reasoning_content, or a turn with calls no content. Both go out for every
// such turn, a turn's own reasoning stays, other upstreams get the request as
// it was, and so does the caller's request.
func TestDeepSeekGetsTheReasoningOfEveryTurn(t *testing.T) {
	const (
		tools   = `"tools":[{"type":"function","function":{"name":"get_weather","parameters":{"type":"object"}}}],`
		user    = `{"role":"user","content":"hi"}`
		called  = `{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{}"}}]}`
		result  = `{"role":"tool","tool_call_id":"call_1","content":"21 C"}`
		said    = `{"role":"assistant","content":"It is 21 C."}`
		thought = `{"role":"assistant","content":"It is 21 C.","reasoning_content":"I know it now."}`
	)
	deepseek := config.ProviderConfig{BaseURL: "https://api.deepseek.com/v1"}
	type turn struct {
		Role      string          `json:"role"`
		Content   json.RawMessage `json:"content"`
		Reasoning *string         `json:"reasoning_content"`
	}
	for _, tc := range []struct {
		name      string
		cfg       config.ProviderConfig
		body      string
		reasoning []string // of every assistant turn; "-" is no field
		content   []string
	}{
		{"with tools", deepseek, `{"model":"m",` + tools + `"messages":[` + user + `,` + called + `,` + result + `,` + said + `,` + thought + `,` + user + `]}`,
			[]string{" ", " ", "I know it now."}, []string{"null", `"It is 21 C."`, `"It is 21 C."`}},
		{"calls in the history only", deepseek, `{"model":"m","messages":[` + user + `,` + called + `,` + result + `]}`, []string{" "}, []string{"null"}},
		{"by type, behind a proxy", config.ProviderConfig{BaseURL: "https://proxy.example/v1", Type: "deepseek"}, `{"model":"m",` + tools + `"messages":[` + user + `,` + said + `,` + user + `]}`,
			[]string{" "}, []string{`"It is 21 C."`}},
		{"behind another address, as it is", config.ProviderConfig{BaseURL: "https://proxy.example/v1"}, `{"model":"m",` + tools + `"messages":[` + user + `,` + said + `,` + user + `]}`,
			[]string{"-"}, []string{`"It is 21 C."`}},
		{"thinking is off", deepseek, `{"model":"m","thinking":{"type":"disabled"},` + tools + `"messages":[` + user + `,` + called + `,` + result + `,` + thought + `,` + user + `]}`,
			[]string{"-", "I know it now."}, []string{"", `"It is 21 C."`}},
		{"no effort", deepseek, `{"model":"m","reasoning_effort":"none",` + tools + `"messages":[` + user + `,` + called + `,` + result + `]}`, []string{"-"}, []string{""}},
		{"no effort beside thinking", deepseek, `{"model":"m","thinking":{"type":"enabled"},"reasoning_effort":"none",` + tools + `"messages":[` + user + `,` + called + `,` + result + `]}`, []string{" "}, []string{"null"}},
		{"no effort, thinking null", deepseek, `{"model":"m","thinking":null,"reasoning_effort":"none",` + tools + `"messages":[` + user + `,` + called + `,` + result + `]}`, []string{"-"}, []string{""}},
		{"some effort", deepseek, `{"model":"m","reasoning_effort":"low",` + tools + `"messages":[` + user + `,` + called + `,` + result + `]}`, []string{" "}, []string{"null"}},
		{"without tools", deepseek, `{"model":"m","messages":[` + user + `,` + said + `,` + user + `]}`, []string{"-"}, []string{`"It is 21 C."`}},
		{"another upstream", config.ProviderConfig{BaseURL: "https://api.groq.com/openai/v1"}, `{"model":"m",` + tools + `"messages":[` + user + `,` + called + `,` + result + `]}`,
			[]string{"-"}, []string{""}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, err := New("deepseek", tc.cfg) // the id says nothing about the address
			if err != nil {
				t.Fatal(err)
			}
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(tc.body), &req); err != nil {
				t.Fatal(err)
			}
			before, _ := json.Marshal(&req)
			for _, stream := range []bool{false, true} {
				sent, err := json.Marshal(p.prepareChatRequest(&req, stream))
				if err != nil {
					t.Fatal(err)
				}
				var got struct {
					Messages []turn `json:"messages"`
				}
				if err := json.Unmarshal(sent, &got); err != nil {
					t.Fatal(err)
				}
				n := 0
				for _, m := range got.Messages {
					if m.Role != "assistant" {
						if m.Reasoning != nil {
							t.Errorf("a %s message has reasoning: %s", m.Role, sent)
						}
						continue
					}
					reasoning := "-"
					if m.Reasoning != nil {
						reasoning = *m.Reasoning
					}
					if reasoning != tc.reasoning[n] || string(m.Content) != tc.content[n] {
						t.Errorf("assistant turn %d has reasoning %q and content %s, want %q and %s", n, reasoning, m.Content, tc.reasoning[n], tc.content[n])
					}
					n++
				}
				if n != len(tc.reasoning) {
					t.Errorf("%d assistant turns, want %d", n, len(tc.reasoning))
				}
			}
			if after, _ := json.Marshal(&req); string(after) != string(before) {
				t.Errorf("the caller's request changed:\n%s\n%s", before, after)
			}
		})
	}
}
