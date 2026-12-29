package logging

import "testing"

func TestFormatLogsWebhookURL(t *testing.T) {
	for _, tc := range []struct {
		in, want string
	}{
		{"http://backend:8000", "http://backend:8000/agentcc/webhook/logs/"},
		{"http://backend:8000/", "http://backend:8000/agentcc/webhook/logs/"},
		{"  http://backend:8000//  ", "http://backend:8000/agentcc/webhook/logs/"},
		{"http://backend-logs-webhook:8000/agentcc/webhook/logs", "http://backend-logs-webhook:8000/agentcc/webhook/logs/"},
		{"http://backend-logs-webhook:8000/agentcc/webhook/logs/", "http://backend-logs-webhook:8000/agentcc/webhook/logs/"},
		{"https://api.example.com/prefix", "https://api.example.com/prefix/agentcc/webhook/logs/"},
	} {
		if got := FormatLogsWebhookURL(tc.in); got != tc.want {
			t.Errorf("FormatLogsWebhookURL(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}
