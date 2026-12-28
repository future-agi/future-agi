package requestview

import (
	"strings"
	"testing"
)

func TestResponsesStructuredToolOutputFieldsReadAndRedacted(t *testing.T) {
	cases := []struct {
		name      string
		item      string
		msgIdx    int
		wantReads []string
		redacted  string
		wantGone  []string
		wantKept  []string
	}{
		{
			name:      "function_call_output input_file filename and file_url",
			item:      `{"type":"function_call_output","call_id":"c1","output":[{"type":"input_file","filename":"secret-name.pdf","file_url":"https://files.example/doc?token=tok-123"}]}`,
			msgIdx:    0,
			wantReads: []string{"secret-name.pdf", "https://files.example/doc?token=tok-123"},
			redacted:  "[REDACTED]\n[REDACTED]",
			wantGone:  []string{"secret-name.pdf", "tok-123"},
			wantKept:  []string{`"filename":"[REDACTED]"`, `"file_url":"[REDACTED]"`},
		},
		{
			name:      "mcp_call structured error.message",
			item:      `{"type":"mcp_call","id":"m1","server_label":"srv","name":"lookup","arguments":"{}","error":{"type":"protocol_error","code":500,"message":"auth failed with tok-456"}}`,
			msgIdx:    1,
			wantReads: []string{"auth failed with tok-456"},
			redacted:  "auth failed with [REDACTED]",
			wantGone:  []string{"tok-456"},
			wantKept:  []string{`"message":"auth failed with [REDACTED]"`},
		},
		{
			name:      "mcp_call output structuredContent string leaves",
			item:      `{"type":"mcp_call","id":"m2","server_label":"srv","name":"fetch","arguments":"{}","output":{"content":[{"type":"text","text":"ok"}],"structuredContent":{"token":"tok-789","nested":{"note":"val-000"}}}}`,
			msgIdx:    1,
			wantReads: []string{"ok", "tok-789", "val-000"},
			redacted:  "ok\n[REDACTED]\nval-000",
			wantGone:  []string{"tok-789"},
			wantKept:  []string{`"token":"[REDACTED]"`, `"note":"val-000"`},
		},
		{
			name:      "mcp_call_output error.message and structuredContent",
			item:      `{"type":"mcp_call_output","call_id":"m3","error":{"message":"err-tok-111"},"output":{"structuredContent":{"secret":"val-222"}}}`,
			msgIdx:    0,
			wantReads: []string{"err-tok-111", "val-222"},
			redacted:  "err-[REDACTED]\n[REDACTED]",
			wantGone:  []string{"err-tok-111", "val-222"},
			wantKept:  []string{`"message":"err-[REDACTED]"`, `"secret":"[REDACTED]"`},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			v := Responses(responsesWithItem(tc.item))
			req := readOK(t, v)
			if tc.msgIdx >= len(req.Messages) {
				t.Fatalf("got %d messages, want index %d", len(req.Messages), tc.msgIdx)
			}
			got := string(req.Messages[tc.msgIdx].Content)
			for _, want := range tc.wantReads {
				if !strings.Contains(got, want) {
					t.Errorf("message[%d] = %s, missing %q", tc.msgIdx, got, want)
				}
			}
			if err := rewrite(t, v, map[int]string{tc.msgIdx: tc.redacted}); err != nil {
				t.Fatalf("ApplyChecks: %v", err)
			}
			body := string(v.Body())
			for _, gone := range tc.wantGone {
				if strings.Contains(body, gone) {
					t.Errorf("redacted body still contains %q: %s", gone, body)
				}
			}
			for _, kept := range tc.wantKept {
				if !strings.Contains(body, kept) {
					t.Errorf("redacted body missing %q: %s", kept, body)
				}
			}
		})
	}
}
