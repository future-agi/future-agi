package models

import (
	"testing"
)

func TestNewTranscriptionResponseExtractsAudioSeconds(t *testing.T) {
	tests := []struct {
		name        string
		body        string
		contentType string
		wantText    string
		wantSeconds float64
	}{
		{
			name:        "usage seconds preferred over duration",
			body:        `{"text":"hello","duration":10.5,"usage":{"type":"duration","seconds":12.25}}`,
			contentType: "application/json",
			wantText:    "hello",
			wantSeconds: 12.25,
		},
		{
			name:        "verbose_json duration extracted when usage absent",
			body:        `{"text":"translated","duration":45.5}`,
			contentType: "application/json; charset=utf-8",
			wantText:    "translated",
			wantSeconds: 45.5,
		},
		{
			name:        "plain json without duration leaves AudioSeconds zero",
			body:        `{"text":"plain"}`,
			contentType: "application/json",
			wantText:    "plain",
			wantSeconds: 0,
		},
		{
			name:        "negative or zero duration ignored",
			body:        `{"text":"bad","duration":-5,"usage":{"seconds":0}}`,
			contentType: "application/json",
			wantText:    "bad",
			wantSeconds: 0,
		},
		{
			name:        "plain text response leaves AudioSeconds zero",
			body:        "raw transcript",
			contentType: "text/plain",
			wantText:    "raw transcript",
			wantSeconds: 0,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			resp, err := NewTranscriptionResponse([]byte(tc.body), tc.contentType)
			if err != nil {
				t.Fatalf("NewTranscriptionResponse() error = %v", err)
			}
			if resp.Text != tc.wantText {
				t.Errorf("Text = %q, want %q", resp.Text, tc.wantText)
			}
			if resp.AudioSeconds != tc.wantSeconds {
				t.Errorf("AudioSeconds = %v, want %v", resp.AudioSeconds, tc.wantSeconds)
			}
			if string(resp.Body) != tc.body {
				t.Errorf("Body = %q, want %q", string(resp.Body), tc.body)
			}
		})
	}
}
