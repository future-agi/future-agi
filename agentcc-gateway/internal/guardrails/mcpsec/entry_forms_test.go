package mcpsec

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/testutil/toolentries"
)

// A blocked tool is blocked in each form of an entry.
func TestABlockedToolInEachFormOfAnEntry(t *testing.T) {
	check := New("mcp", map[string]any{"blocked_tools": toolentries.Other})
	open, passed := New("mcp", map[string]any{}), 0
	for _, entry := range toolentries.Entries() {
		req := &models.ChatCompletionRequest{}
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"tools":[`+entry+`]}`), req); err != nil {
			t.Fatal(err)
		}
		if got := open.Check(context.Background(), &guardrails.CheckInput{Request: req}); !got.Pass {
			t.Errorf("without a blocked tool %s is refused: %s", entry, got.Message)
		}
		if got := check.Check(context.Background(), &guardrails.CheckInput{Request: req}); !got.Pass {
			continue
		}
		passed++
		sent, _ := json.Marshal(req.Tools[0])
		for _, tool := range toolentries.Readings(sent) {
			if tool.Name == toolentries.Other {
				t.Errorf("%s passes, which can be %+v", sent, tool)
			}
		}
	}
	if passed == 0 {
		t.Error("nothing passes")
	}
}

func TestAnEntryWithVeryManyMembers(t *testing.T) {
	check := New("mcp", map[string]any{"blocked_tools": toolentries.Other})
	req := &models.ChatCompletionRequest{}
	if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"tools":[`+toolentries.Large(200_000)+`]}`), req); err != nil {
		t.Fatal(err)
	}
	started := time.Now()
	if got := check.Check(context.Background(), &guardrails.CheckInput{Request: req}); got.Pass || time.Since(started) > 20*time.Second {
		t.Errorf("%+v after %s", got, time.Since(started))
	}
	ended, end := context.WithCancel(context.Background())
	end()
	if got := check.Check(ended, &guardrails.CheckInput{Request: req}); got.Pass || got.Err == nil {
		t.Errorf("after the end of the request: %+v", got)
	}
}
