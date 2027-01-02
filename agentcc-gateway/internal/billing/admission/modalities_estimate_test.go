package admission

import (
	"encoding/binary"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func makeTestWAV(seconds int) []byte {
	sampleRate := uint32(16000)
	channels := uint16(1)
	bitsPerSample := uint16(16)
	dataSize := uint32(seconds) * sampleRate * uint32(channels) * uint32(bitsPerSample/8)
	buf := make([]byte, 44+dataSize)
	copy(buf[0:4], "RIFF")
	binary.LittleEndian.PutUint32(buf[4:8], 36+dataSize)
	copy(buf[8:12], "WAVE")
	copy(buf[12:16], "fmt ")
	binary.LittleEndian.PutUint32(buf[16:20], 16)
	binary.LittleEndian.PutUint16(buf[20:22], 1)
	binary.LittleEndian.PutUint16(buf[22:24], channels)
	binary.LittleEndian.PutUint32(buf[24:28], sampleRate)
	binary.LittleEndian.PutUint32(buf[28:32], sampleRate*uint32(channels)*uint32(bitsPerSample/8))
	binary.LittleEndian.PutUint16(buf[32:34], channels*(bitsPerSample/8))
	binary.LittleEndian.PutUint16(buf[34:36], bitsPerSample)
	copy(buf[36:40], "data")
	binary.LittleEndian.PutUint32(buf[40:44], dataSize)
	return buf
}

func TestNonChatModalitiesWorstCaseEstimates(t *testing.T) {
	lookup := func(card models.PriceCard) models.PriceLookup {
		return func(_, _, _ string) (models.PriceCard, bool) { return card, true }
	}

	// 1. Embedding: input-only card produces positive hold with markup.
	embRC := &models.RequestContext{
		EndpointType:     "embedding",
		EmbeddingRequest: &models.EmbeddingRequest{Model: "text-embedding-3-small", Input: json.RawMessage(`"hello world"`)},
	}
	est := WorstCase(embRC, "p", "m", lookup(models.PriceCard{Prompt: 2e-8}), 500, 1024)
	if !est.Priced || est.Micros < 1 {
		t.Fatalf("embedding est = %+v, want priced >= 1 micro", est)
	}
	// Embedding with zero unfree card fails closed.
	if bad := WorstCase(embRC, "p", "m", lookup(models.PriceCard{}), 500, 1024); bad.Priced {
		t.Fatalf("unpriced embedding est = %+v, want Priced=false", bad)
	}

	// 2. Image: per-image card scales with N; ImagePerToken fails closed.
	n := 3
	imgRC := &models.RequestContext{
		EndpointType: "image",
		ImageRequest: &models.ImageRequest{Model: "flux-pro", Prompt: "a mountain", N: &n},
	}
	imgEst := WorstCase(imgRC, "p", "m", lookup(models.PriceCard{Image: 0.04}), 500, 1024)
	// 3 * $0.04 = $0.12 = 120000 micros; +5% = 126000 micros.
	if !imgEst.Priced || imgEst.Micros != 126000 {
		t.Fatalf("per-image est = %+v, want Priced=true Micros=126000", imgEst)
	}
	perTok := WorstCase(imgRC, "p", "m", lookup(models.PriceCard{Prompt: 2e-6, Completion: 1e-5, Image: 2e-6, ImagePerToken: true}), 500, 1024)
	if perTok.Priced {
		t.Fatalf("ImagePerToken image est = %+v, want fail-closed Priced=false", perTok)
	}
	tokImg := WorstCase(imgRC, "p", "m", lookup(models.PriceCard{Prompt: 5e-6, Completion: 3e-5}), 0, 1024)
	if !tokImg.Priced || tokImg.Micros <= 0 {
		t.Fatalf("token-priced image est = %+v, want Priced=true > 0", tokImg)
	}

	// 3. Speech: input-only per-char card bills chars; token-pair rejected.
	speechRC := &models.RequestContext{
		EndpointType:  "speech",
		SpeechRequest: &models.SpeechRequest{Model: "tts-1", Input: "hello world", Voice: "alloy"},
	}
	spEst := WorstCase(speechRC, "p", "m", lookup(models.PriceCard{Prompt: 0.000015}), 0, 1024)
	// 11 chars * $0.000015 = $0.000165 = 165 micros
	if !spEst.Priced || spEst.Micros != 165 {
		t.Fatalf("speech est = %+v, want Priced=true Micros=165", spEst)
	}
	if bad := WorstCase(speechRC, "p", "m", lookup(models.PriceCard{Prompt: 1e-6, Completion: 2e-6}), 0, 1024); bad.Priced {
		t.Fatalf("token-pair speech est = %+v, want fail-closed Priced=false", bad)
	}

	// 4. Transcription: WAV header reads exact seconds; non-WAV uses conservative byte bound.
	wavRC := &models.RequestContext{
		EndpointType:     "transcription",
		TranscriptionReq: &models.TranscriptionRequest{Model: "whisper-1", FileData: makeTestWAV(10)},
	}
	wavEst := WorstCase(wavRC, "p", "m", lookup(models.PriceCard{Audio: 0.0001}), 0, 1024)
	// 10s * $0.0001 = $0.001 = 1000 micros
	if !wavEst.Priced || wavEst.Micros != 1000 {
		t.Fatalf("wav transcription est = %+v, want Priced=true Micros=1000", wavEst)
	}
	mp3RC := &models.RequestContext{
		EndpointType:     "transcription",
		TranscriptionReq: &models.TranscriptionRequest{Model: "whisper-1", FileData: make([]byte, 2500)},
	}
	mp3Est := WorstCase(mp3RC, "p", "m", lookup(models.PriceCard{Audio: 0.0001}), 0, 1024)
	// ceil(2500/500) = 5s -> 500 micros
	if !mp3Est.Priced || mp3Est.Micros != 500 {
		t.Fatalf("compressed audio est = %+v, want Priced=true Micros=500", mp3Est)
	}

	// 5. Rerank: per-request (scaled by search units) and input-token-only cards.
	rerankRC := &models.RequestContext{
		EndpointType:  "rerank",
		RerankRequest: &models.RerankRequest{Model: "rerank-v3", Query: "cats", Documents: []string{"doc1", "doc2"}},
	}
	rrReq := WorstCase(rerankRC, "p", "m", lookup(models.PriceCard{Request: 0.002}), 0, 1024)
	if !rrReq.Priced || rrReq.Micros != 2000 {
		t.Fatalf("rerank request est = %+v, want Priced=true Micros=2000", rrReq)
	}
	rrTok := WorstCase(rerankRC, "p", "m", lookup(models.PriceCard{Prompt: 1e-6}), 0, 1024)
	if !rrTok.Priced || rrTok.Micros <= 0 {
		t.Fatalf("rerank token est = %+v, want Priced=true > 0", rrTok)
	}

	// 6. Native /v1/responses: uses ResponsesBodyLen + ResponsesMaxOutputTokens.
	respRC := &models.RequestContext{
		EndpointType:             "responses",
		ResponsesBodyLen:         200,
		ResponsesMaxOutputTokens: 500,
	}
	respEst := WorstCase(respRC, "p", "m", lookup(models.PriceCard{Prompt: 1e-6, Completion: 2e-6}), 0, 1024)
	// (200+256)*1e-6 + 500*2e-6 = 456 + 1000 = 1456 micros
	if !respEst.Priced || respEst.Micros != 1456 {
		t.Fatalf("native responses est = %+v, want Priced=true Micros=1456", respEst)
	}
}
