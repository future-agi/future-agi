package server

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// managedEndpoint reports whether managed models serve rc's endpoint: chat
// completions, the Anthropic Messages API (/v1/messages), structured decisions
// (/v1/systemone and /v1/decisions), embeddings (/v1/embeddings), image
// generations (/v1/images/generations), text-to-speech (/v1/audio/speech and
// /v1/audio/speech/stream), audio transcriptions and translations
// (/v1/audio/transcriptions and /v1/audio/translations), rerank (/v1/rerank),
// responses (/v1/responses), and async video generation (/v1/videos).
//
// Each endpoint rewrites the upstream model ID, reserves a conservative hold
// before dispatch, settles exact upstream-reported or catalog-priced cost (or
// voids on pre-send rejection), and fails closed when a model lacks billable
// pricing for that endpoint. Token-counting (/v1/messages/count_tokens),
// WebSocket speech relays, vector stores, assistants, and files stay BYOK-only.
func managedEndpoint(rc *models.RequestContext) bool {
	switch rc.EndpointType {
	case "", "chat", "anthropic_messages", "decision",
		"embedding", "image", "speech", "speech_stream",
		"transcription", "translation", "rerank", "responses", "video":
		return true
	}
	return false
}
