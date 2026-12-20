package mcp

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func upstreamRateLimitDenial(retry int) *Denial {
	return &Denial{Type: models.ErrTypeRateLimit, Code: ratelimit.Code, Message: ratelimit.Message, RetryAfterSec: retry}
}

// The REST connector runtime answers vendor failures as MCP tool results.
// Recognize only its canonical rate-limit code, not arbitrary vendor text or
// status-like fields. Rebuild the denial so no upstream text or extra metadata
// is reflected to clients, metering or traces.
func upstreamRateLimitResult(result *ToolCallResult) *Denial {
	if !result.IsError {
		return nil
	}
	var meta map[string]json.RawMessage
	if json.Unmarshal(result.Meta, &meta) != nil {
		return nil
	}
	var obj struct {
		Code     string `json:"code"`
		Metadata struct {
			Retry json.RawMessage `json:"retry_after_s"`
		} `json:"metadata"`
	}
	if json.Unmarshal(meta[MetaKeyError], &obj) != nil || obj.Code != ratelimit.Code {
		return nil
	}
	var retry int
	if json.Unmarshal(obj.Metadata.Retry, &retry) != nil {
		retry = 0
	}
	if retry != 0 {
		retry = max(1, min(ratelimit.MaxRetryAfterSec, retry))
	}
	return upstreamRateLimitDenial(retry)
}
