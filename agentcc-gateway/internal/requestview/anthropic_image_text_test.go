package requestview

import (
	"encoding/json"
	"reflect"
	"testing"
)

// An Anthropic image content block can carry a text field alongside its source;
// the view reads it with the turn and writes a rewrite back to the block.
func TestAnthropic_ImageBlockTextReadAndRewritten(t *testing.T) {
	for _, tc := range []struct {
		name      string
		body      string
		wantShape []string
		rewrite   func(t *testing.T, v *View) error
		wantText  string
	}{
		{
			name:      "base64 image with text",
			body:      `{"model":"m","max_tokens":5,"messages":[{"role":"user","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"AAAA"},"text":"caption 555-1234"}]}]}`,
			wantShape: []string{`user: [{"image_url":{"url":"data:image/png;base64,AAAA"},"type":"image_url"},{"text":"caption 555-1234","type":"text"}]`},
			rewrite: func(t *testing.T, v *View) error {
				req := readOK(t, v)
				var parts []map[string]any
				if err := json.Unmarshal(req.Messages[0].Content, &parts); err != nil {
					t.Fatalf("unmarshal parts: %v", err)
				}
				parts[1]["text"] = "caption [REDACTED]"
				req.Messages[0].Content, _ = json.Marshal(parts)
				return v.ApplyChecks()
			},
			wantText: "caption [REDACTED]",
		},
		{
			name:      "file image with text",
			body:      `{"model":"m","max_tokens":5,"messages":[{"role":"user","content":[{"type":"image","source":{"type":"file","file_id":"f1"},"text":"caption 555-1234"}]}]}`,
			wantShape: []string{"user: caption 555-1234"},
			rewrite: func(t *testing.T, v *View) error {
				return rewrite(t, v, map[int]string{0: "caption [REDACTED]"})
			},
			wantText: "caption [REDACTED]",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			v := Anthropic([]byte(tc.body))
			got := shape(t, readOK(t, v))
			if !reflect.DeepEqual(got, tc.wantShape) {
				t.Fatalf("chat shape\n got %q\nwant %q", got, tc.wantShape)
			}
			if err := tc.rewrite(t, v); err != nil {
				t.Fatalf("ApplyChecks: %v", err)
			}
			var parsed struct {
				Messages []struct {
					Content []struct {
						Text string `json:"text"`
					} `json:"content"`
				} `json:"messages"`
			}
			if err := json.Unmarshal(v.Body(), &parsed); err != nil {
				t.Fatalf("unmarshal body: %v", err)
			}
			if gotText := parsed.Messages[0].Content[0].Text; gotText != tc.wantText {
				t.Fatalf("rewritten text = %q, want %q", gotText, tc.wantText)
			}
		})
	}
}
