package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// What the tool-call limits are counted on: the gateway's own memory only when
// it is configured as the only one, else Redis, which refuses while absent.
func TestToolCallCountsWired(t *testing.T) {
	cfg := config.DefaultConfig()
	shared := redisstate.NewToolCallBudgetStore(nil)
	if _, ok := toolCallCounts(&wiringDeps{cfg: cfg}, shared).(*redisstate.ToolCallBudgetStore); !ok {
		t.Fatal("a gateway that may be one of several counts for itself")
	}
	cfg.MCP.RateLimit.Local = true
	if _, ok := toolCallCounts(&wiringDeps{cfg: cfg}, shared).(*redisstate.MemoryToolCallCounts); !ok {
		t.Fatal("the only gateway of an install does not count in its memory")
	}
	if _, ok := toolCallCounts(&wiringDeps{cfg: cfg, redis: &redisstate.Client{}}, shared).(*redisstate.ToolCallBudgetStore); !ok {
		t.Fatal("a gateway with Redis does not count on it")
	}
	cfg.MCP.RateLimit.Replicas = 2
	if _, ok := toolCallCounts(&wiringDeps{cfg: cfg}, shared).(*redisstate.ToolCallBudgetStore); !ok {
		t.Fatal("one of two gateways whose Redis cannot be used counts for itself")
	}
}
