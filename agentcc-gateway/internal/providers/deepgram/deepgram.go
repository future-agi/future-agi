// Package deepgram serves Deepgram's pre-recorded transcription and Aura synthesis on the OpenAI audio endpoints, and relays its streaming APIs through the embedded speech provider.
package deepgram

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
)

const (
	vendorDeepgram = "deepgram"

	listenPath = "/v1/listen"
	speakPath  = "/v1/speak"
	authScheme = "Token "

	transcriptJSON = "json"
	transcriptText = "text"

	contentTypeJSON          = "application/json"
	contentTypeText          = "text/plain; charset=utf-8"
	contentTypeOctetStream   = "application/octet-stream"
	defaultSpeechContentType = "audio/mpeg"

	errCodeUnsupportedResponseFormat = "unsupported_response_format"

	defaultTimeout       = 60 * time.Second
	defaultMaxConcurrent = 100
	defaultConnPoolSize  = 100
	idleConnTimeout      = 90 * time.Second

	maxTranscriptBodyBytes = 10 * 1024 * 1024
	maxErrorBodyBytes      = 1024 * 1024
	maxErrorBodyLength     = 500
)

type speechFormat struct {
	encoding  string
	container string
}

var speechFormats = map[string]speechFormat{
	"":     {encoding: "mp3"},
	"mp3":  {encoding: "mp3"},
	"opus": {encoding: "opus"},
	"aac":  {encoding: "aac"},
	"flac": {encoding: "flac"},
	"wav":  {encoding: "linear16", container: "wav"},
	"pcm":  {encoding: "linear16", container: "none"},
}

type Provider struct {
	*speech.Provider
	baseURL    string
	apiKey     string
	httpClient *http.Client
	semaphore  chan struct{}
}

func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	cfg.APIFormat = vendorDeepgram
	if strings.TrimSpace(cfg.BaseURL) == "" {
		cfg.BaseURL = "https://api.deepgram.com"
	}
	speechProvider, err := speech.New(id, cfg)
	if err != nil {
		return nil, err
	}

	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = defaultTimeout
	}

	maxConcurrent := cfg.MaxConcurrent
	if maxConcurrent == 0 {
		maxConcurrent = defaultMaxConcurrent
	}

	poolSize := cfg.ConnPoolSize
	if poolSize == 0 {
		poolSize = defaultConnPoolSize
	}

	transport := answer.Transport(&http.Transport{
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     idleConnTimeout,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
	})

	return &Provider{
		Provider: speechProvider,
		baseURL:  speechProvider.BaseURL(),
		apiKey:   cfg.APIKey,
		httpClient: &http.Client{
			Transport:     transport,
			CheckRedirect: common.ProviderCheckRedirect(cfg.Headers),
			Timeout:       timeout,
		},
		semaphore: make(chan struct{}, maxConcurrent),
	}, nil
}

func (p *Provider) ClientTimeout() time.Duration {
	return p.httpClient.Timeout
}

func (p *Provider) Close() error {
	p.httpClient.CloseIdleConnections()
	return p.Provider.Close()
}

func (p *Provider) acquireSemaphore(ctx context.Context) error {
	select {
	case p.semaphore <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (p *Provider) releaseSemaphore() {
	<-p.semaphore
}

type listenResponse struct {
	Metadata struct {
		Duration float64 `json:"duration"`
	} `json:"metadata"`
	Results struct {
		Channels []struct {
			Alternatives []struct {
				Transcript string `json:"transcript"`
			} `json:"alternatives"`
		} `json:"channels"`
	} `json:"results"`
}

// CreateTranscription transcribes pre-recorded audio via Deepgram's listen API; prompt and temperature are not forwarded because Deepgram has no equivalent.
func (p *Provider) CreateTranscription(ctx context.Context, req *models.TranscriptionRequest) (*models.TranscriptionResponse, error) {
	switch req.ResponseFormat {
	case "", transcriptJSON, transcriptText:
	default:
		return nil, models.ErrBadRequest(errCodeUnsupportedResponseFormat,
			fmt.Sprintf("deepgram: transcription supports json and text response_format, not %q", req.ResponseFormat))
	}

	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("deepgram: concurrency limit reached")
	}
	defer p.releaseSemaphore()

	query := url.Values{}
	query.Set("model", bareModel(req.Model))
	// Enable punctuation and casing to match OpenAI transcription output.
	query.Set("smart_format", "true")
	if req.Language != "" {
		query.Set("language", req.Language)
	}

	endpoint := p.baseURL + listenPath + "?" + query.Encode()
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(req.FileData))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("deepgram: creating transcription request: %v", err))
	}
	httpReq.Header.Set("Content-Type", contentTypeOctetStream)
	httpReq.Header.Set("Authorization", authScheme+p.apiKey)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("deepgram: transcription request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("deepgram: transcription request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, maxTranscriptBodyBytes)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "deepgram: reading transcription response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, parseError(resp.StatusCode, respBody, p.apiKey)
	}

	var listen listenResponse
	if err := answer.Unmarshal(ctx, respBody, &listen); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("deepgram: parsing transcription response: %v", err))
	}
	if len(listen.Results.Channels) == 0 || len(listen.Results.Channels[0].Alternatives) == 0 {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, "deepgram: no transcript in response")
	}

	transcript := listen.Results.Channels[0].Alternatives[0].Transcript
	if req.ResponseFormat == transcriptText {
		return &models.TranscriptionResponse{
			Text:         transcript,
			Body:         []byte(transcript),
			ContentType:  contentTypeText,
			AudioSeconds: listen.Metadata.Duration,
		}, nil
	}

	body, err := json.Marshal(models.TranscriptionResponse{Text: transcript})
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("deepgram: marshaling transcription response: %v", err))
	}

	return &models.TranscriptionResponse{
		Text:         transcript,
		Body:         body,
		ContentType:  contentTypeJSON,
		AudioSeconds: listen.Metadata.Duration,
	}, nil
}

type speakRequest struct {
	Text string `json:"text"`
}

func (p *Provider) CreateSpeech(ctx context.Context, req *models.SpeechRequest) (io.ReadCloser, string, error) {
	format, ok := speechFormats[req.ResponseFormat]
	if !ok {
		return nil, "", models.ErrBadRequest(errCodeUnsupportedResponseFormat,
			fmt.Sprintf("deepgram: text-to-speech does not support response_format %q", req.ResponseFormat))
	}

	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, "", models.ErrGatewayTimeout("deepgram: concurrency limit reached")
	}

	payload, err := json.Marshal(speakRequest{Text: req.Input})
	if err != nil {
		p.releaseSemaphore()
		return nil, "", models.ErrInternal(fmt.Sprintf("deepgram: marshaling speech request: %v", err))
	}

	query := url.Values{}
	query.Set("model", composeSpeechModel(req.Model, req.Voice))
	query.Set("encoding", format.encoding)
	if format.container != "" {
		query.Set("container", format.container)
	}
	if req.Speed != nil {
		query.Set("speed", strconv.FormatFloat(*req.Speed, 'f', -1, 64))
	}

	endpoint := p.baseURL + speakPath + "?" + query.Encode()
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
	if err != nil {
		p.releaseSemaphore()
		return nil, "", models.ErrInternal(fmt.Sprintf("deepgram: creating speech request: %v", err))
	}
	httpReq.Header.Set("Content-Type", contentTypeJSON)
	httpReq.Header.Set("Authorization", authScheme+p.apiKey)

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		p.releaseSemaphore()
		if common.TimedOut(ctx, err) {
			return nil, "", models.ErrGatewayTimeout("deepgram: speech request timed out")
		}
		return nil, "", models.ErrUpstreamProvider(0, fmt.Sprintf("deepgram: speech request failed: %s", common.TransportCause(err)))
	}

	if resp.StatusCode != http.StatusOK {
		errBody, readErr := io.ReadAll(io.LimitReader(resp.Body, maxErrorBodyBytes))
		_ = resp.Body.Close()
		p.releaseSemaphore()
		if readErr != nil {
			return nil, "", common.ReadError(readErr, resp.StatusCode, "deepgram: reading speech response")
		}
		return nil, "", parseError(resp.StatusCode, errBody, p.apiKey)
	}

	contentType := resp.Header.Get("Content-Type")
	if contentType == "" {
		contentType = defaultSpeechContentType
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, contentType, nil
}

type semaphoreReadCloser struct {
	io.ReadCloser
	release     func()
	releaseOnce sync.Once
}

func (stream *semaphoreReadCloser) Close() error {
	err := stream.ReadCloser.Close()
	stream.releaseOnce.Do(stream.release)
	return err
}

func bareModel(model string) string {
	if prefix, after, found := strings.Cut(model, "/"); found && prefix != "" {
		return after
	}
	return model
}

func composeSpeechModel(model, voice string) string {
	bare := bareModel(model)
	if voice == "" {
		return bare
	}
	if bare == "" {
		return voice
	}
	if bare == voice || strings.HasSuffix(bare, "-"+voice) {
		return bare
	}
	return bare + "-" + voice
}

type errorResponse struct {
	ErrCode   string `json:"err_code"`
	ErrMsg    string `json:"err_msg"`
	RequestID string `json:"request_id"`
}

func parseError(status int, body []byte, secrets ...string) *models.APIError {
	var errResp errorResponse
	if err := json.Unmarshal(body, &errResp); err == nil && errResp.ErrMsg != "" {
		return &models.APIError{
			Status:  mapStatus(status),
			Type:    mapErrorType(status),
			Code:    fmt.Sprintf("provider_%d", status),
			Message: common.RedactProviderText(errResp.ErrMsg, secrets...),
		}
	}

	message := common.ErrorExcerpt(body, maxErrorBodyLength, secrets...)
	return models.ErrUpstreamProvider(status, fmt.Sprintf("deepgram error (HTTP %d): %s", status, message))
}

func mapStatus(status int) int {
	switch {
	case status == http.StatusTooManyRequests:
		return http.StatusTooManyRequests
	case status >= http.StatusInternalServerError:
		return http.StatusBadGateway
	case status >= http.StatusBadRequest:
		return status
	default:
		return http.StatusBadGateway
	}
}

func mapErrorType(status int) string {
	switch {
	case status == http.StatusUnauthorized:
		return models.ErrTypeAuthentication
	case status == http.StatusForbidden:
		return models.ErrTypePermission
	case status == http.StatusNotFound:
		return models.ErrTypeNotFound
	case status == http.StatusTooManyRequests:
		return models.ErrTypeRateLimit
	case status >= http.StatusBadRequest && status < http.StatusInternalServerError:
		return models.ErrTypeInvalidRequest
	default:
		return models.ErrTypeUpstream
	}
}
