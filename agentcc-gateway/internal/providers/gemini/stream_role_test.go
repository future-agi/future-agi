package gemini

import "testing"

// The first delta of a stream names the role, whatever it carries, and no other
// one does.
func TestTheFirstDeltaNamesTheRole(t *testing.T) {
	const usage = `{"usageMetadata":{"promptTokenCount":3,"totalTokenCount":3}}`
	for name, tc := range map[string]struct {
		events []string
		want   []string // of each chunk; "-" is a chunk without a choice
	}{
		"text": {[]string{
			`{"candidates":[{"content":{"role":"model","parts":[{"text":"It is "}]}}]}`,
			`{"candidates":[{"content":{"role":"model","parts":[{"text":"21 C."}]},"finishReason":"STOP"}]}`,
		}, []string{"assistant", ""}},
		"a call": {[]string{
			`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"get_weather","args":{}}}]}}]}`,
			`{"candidates":[{"content":{"role":"model","parts":[{"text":""}]},"finishReason":"STOP"}]}`,
		}, []string{"assistant", ""}},
		"usage first": {[]string{usage, `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]}}]}`}, []string{"-", "assistant"}},
		"only an end": {[]string{`{"candidates":[{"finishReason":"MAX_TOKENS"}]}`}, []string{"assistant"}},
		"blocked":     {[]string{`{"promptFeedback":{"blockReason":"SAFETY"}}`}, []string{"assistant"}},
	} {
		t.Run(name, func(t *testing.T) {
			state := newStreamState("gemini-3-flash")
			for i, event := range tc.events {
				chunk, err := state.parseStreamData(event)
				if err != nil {
					t.Fatal(err)
				}
				got := "-"
				if len(chunk.Choices) > 0 {
					got = chunk.Choices[0].Delta.Role
				}
				if got != tc.want[i] {
					t.Errorf("chunk %d names the role %q, want %q", i, got, tc.want[i])
				}
			}
		})
	}
}
