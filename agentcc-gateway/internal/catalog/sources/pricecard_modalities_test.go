package sources

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
)

func TestPriceCardNonChatModalities(t *testing.T) {
	now := time.Date(2026, 10, 15, 0, 0, 0, 0, time.UTC)
	card, err := ParsePriceCard([]byte(`{
		"provider": "managed-direct",
		"upstream_slug": "direct",
		"as_of": "2026-10-01",
		"data_collection": "deny",
		"models": [
			{"id": "embed-small", "mode": "embedding", "modalities": {"input": ["text"], "output": ["embeddings"]}, "prices": {"prompt": "0.00000002"}},
			{"id": "flux-pro", "mode": "image_generation", "modalities": {"input": ["text"], "output": ["image"]}, "prices": {"image": "0.04"}},
			{"id": "tts-1", "mode": "audio_speech", "modalities": {"input": ["text"], "output": ["audio"]}, "prices": {"prompt": "0.000015"}},
			{"id": "whisper-1", "mode": "audio_transcription", "modalities": {"input": ["audio"], "output": ["text"]}, "prices": {"audio": "0.0001"}},
			{"id": "rerank-v3", "mode": "rerank", "modalities": {"input": ["text"], "output": ["rerank"]}, "prices": {"prompt": "0.00000005"}},
			{"id": "chat-half", "mode": "chat", "prices": {"prompt": "0.000001"}}
		]
	}`))
	if err != nil {
		t.Fatalf("ParsePriceCard: %v", err)
	}
	store := catalog.NewStore()
	store.Put(card.Snapshot("managed-direct", now))
	cat := store.Load()
	for _, id := range []string{"embed-small", "flux-pro", "tts-1", "whisper-1", "rerank-v3"} {
		if !cat.ServesManaged("managed-direct", id) {
			m, _ := cat.Get("managed-direct", id)
			t.Errorf("%s: ServesManaged=false (model=%+v)", id, m)
		}
	}
	if cat.ServesManaged("managed-direct", "chat-half") {
		t.Error("chat-half with omitted completion must stay unpriced/unbillable")
	}
}
