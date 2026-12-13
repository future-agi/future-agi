package logging

import "testing"

func TestReEnqueueDropsCountedWithoutSpool(t *testing.T) {
	f := NewLogFlusher("http://127.0.0.1:0/agentcc/webhook/logs/", "", 0, 2)
	// Fill buffer to capacity (2)
	f.Enqueue(TraceRecord{RequestID: "r1"})
	f.Enqueue(TraceRecord{RequestID: "r2"})

	// Buffer full -> all 2 re-enqueued records dropped
	f.reEnqueue([]TraceRecord{{RequestID: "r3"}, {RequestID: "r4"}})
	if got := f.droppedRecords.Load(); got != 2 {
		t.Fatalf("expected 2 dropped records on full reEnqueue, got %d", got)
	}

	// Partial capacity (1 slot left) -> 1 re-enqueued, 2 dropped
	f.mu.Lock()
	f.buffer = f.buffer[:1]
	f.mu.Unlock()
	f.reEnqueue([]TraceRecord{{RequestID: "r5"}, {RequestID: "r6"}, {RequestID: "r7"}})
	if got := f.droppedRecords.Load(); got != 4 {
		t.Fatalf("expected 4 total dropped records after partial reEnqueue, got %d", got)
	}
}

func TestFormatLogsWebhookURL(t *testing.T) {
	cases := map[string]string{
		"http://backend:8000":                            "http://backend:8000/agentcc/webhook/logs/",
		"http://backend:8000/":                           "http://backend:8000/agentcc/webhook/logs/",
		"http://logs-webhook:8000/agentcc/webhook/logs":  "http://logs-webhook:8000/agentcc/webhook/logs/",
		"http://logs-webhook:8000/agentcc/webhook/logs/": "http://logs-webhook:8000/agentcc/webhook/logs/",
	}
	for in, want := range cases {
		if got := FormatLogsWebhookURL(in); got != want {
			t.Errorf("FormatLogsWebhookURL(%q) = %q, want %q", in, got, want)
		}
	}
}
