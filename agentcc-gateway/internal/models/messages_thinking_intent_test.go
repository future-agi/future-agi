package models

import (
	"runtime"
	"testing"
)

func TestRequestContextReleaseZerosMessagesThinkingIntent(t *testing.T) {
	prev := runtime.GOMAXPROCS(1)
	defer runtime.GOMAXPROCS(prev)

	rc := AcquireRequestContext()
	rc.MessagesThinkingIntent = MessagesThinkingIntent{
		Active:               true,
		AskedLow:             true,
		SentThinking:         true,
		NonGemini3Level:      "high",
		FirstHadThinkingDrop: true,
	}

	cp := rc.CloneRequest()
	if cp.MessagesThinkingIntent != rc.MessagesThinkingIntent {
		t.Fatalf("CloneRequest did not copy MessagesThinkingIntent: got %+v, want %+v", cp.MessagesThinkingIntent, rc.MessagesThinkingIntent)
	}
	cp.Release()

	rc.Release()

	reused := AcquireRequestContext()
	defer reused.Release()
	if reused.MessagesThinkingIntent != (MessagesThinkingIntent{}) {
		t.Fatalf("reused RequestContext kept stale MessagesThinkingIntent: %+v", reused.MessagesThinkingIntent)
	}
}
