package models

import (
	"runtime"
	"testing"
)

func TestRequestContextReleaseZerosMessagesThinkingIntent(t *testing.T) {
	prev := runtime.GOMAXPROCS(1)
	defer runtime.GOMAXPROCS(prev)

	want := MessagesThinkingIntent{
		Active:               true,
		AskedLow:             true,
		SentThinking:         true,
		NonGemini3Level:      "high",
		FirstHadThinkingDrop: true,
	}

	orig := AcquireRequestContext()
	orig.MessagesThinkingIntent = want
	cp := orig.CloneRequest()
	if cp.MessagesThinkingIntent != want {
		t.Fatalf("CloneRequest did not copy MessagesThinkingIntent: got %+v, want %+v", cp.MessagesThinkingIntent, want)
	}
	cp.Release()
	orig.Release()

	const maxAttempts = 64
	reusedSame := false
	for range maxAttempts {
		rc := AcquireRequestContext()
		rc.MessagesThinkingIntent = want
		rc.Release()

		reused := AcquireRequestContext()
		if reused == rc {
			reusedSame = true
			if reused.MessagesThinkingIntent != (MessagesThinkingIntent{}) {
				reused.Release()
				t.Fatalf("reused RequestContext kept stale MessagesThinkingIntent: %+v", reused.MessagesThinkingIntent)
			}
		}
		reused.Release()
		if reusedSame {
			break
		}
	}
	if !reusedSame {
		t.Fatalf("sync.Pool did not return the released RequestContext after %d attempts", maxAttempts)
	}
}
