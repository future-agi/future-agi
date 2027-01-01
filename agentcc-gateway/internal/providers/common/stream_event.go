package common

import (
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ChatEvent decodes the data of one event of a chat stream in OpenAI's format: a
// chunk, or the upstream's error with its evidence, which envelope reads. Only data
// that is no chunk, or that names an error, is decoded again to look for one.
func ChatEvent(data []byte, envelope func([]byte) (*models.APIError, models.StreamChunk)) (chunk models.StreamChunk, failure *models.APIError, evidence models.StreamChunk, err error) {
	// The method, not json.Unmarshal, which would check data twice.
	err = chunk.UnmarshalJSON(data)
	if err != nil || namesError(chunk.Extra) {
		failure, evidence = envelope(data)
	}
	return chunk, failure, evidence, err
}

// namesError says whether one of a chunk's extra fields is an "error", in any case, as
// encoding/json finds it.
func namesError(extra map[string]json.RawMessage) bool {
	for name := range extra {
		if strings.EqualFold(name, "error") {
			return true
		}
	}
	return false
}
