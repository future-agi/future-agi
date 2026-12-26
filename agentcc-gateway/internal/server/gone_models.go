package server

import (
	"errors"
	"iter"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Only the provider knows whether a model is gone, so auto asks for one past its day as
// before. To make that one 404 and not one for each call, the answer is kept for a
// while: auto then tries the other models of its plan first and asks again at the end. A
// call that names the model is always sent.

const (
	goneFor       = 10 * time.Minute
	maxGoneModels = 10_000
)

// goneModels is the provider's last answer for each model that it said is gone, by
// EndedModel.At. The zero value is empty.
type goneModels struct {
	mu     sync.Mutex
	answer map[string]goneAnswer
}

type goneAnswer struct {
	until time.Time
	err   models.APIError
}

func (g *goneModels) get(at string, now time.Time) *models.APIError {
	g.mu.Lock()
	defer g.mu.Unlock()
	known, ok := g.answer[at]
	if !ok || !now.Before(known.until) {
		return nil
	}
	return &known.err
}

// note keeps err when it says that the model is gone, and forgets the model when it
// was served.
func (g *goneModels) note(at string, now time.Time, err error) {
	var said *models.APIError
	if at == "" || (err != nil && (!errors.As(err, &said) || !routing.IsModelGone(said))) {
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if err == nil {
		delete(g.answer, at)
		return
	}
	if len(g.answer) >= maxGoneModels {
		g.answer = nil
	}
	if g.answer == nil {
		g.answer = map[string]goneAnswer{}
	}
	g.answer[at] = goneAnswer{until: now.Add(goneFor), err: *said}
}

// mayBeGone reports whether a day of model's vendor is past: the one of providerID's
// host, or OpenAI's, since another address can pass the name on to OpenAI.
func (h *Handlers) mayBeGone(orgCfg *tenant.OrgConfig, providerID, model string) bool {
	_, ended := h.endedModel(orgCfg, providerID, model)
	return ended || h.endedAtOpenAI(model)
}

func (h *Handlers) endedAtOpenAI(model string) bool {
	if h.deprecations == nil || model == "" {
		return false
	}
	_, ended := h.deprecations.Ended(modeldb.OpenAIAPI, model, h.deprecationNow())
	return ended
}

// goneAt is EndedModel.At for model on providerID. An answer can be about the access of
// one organization, so it is kept for that organization.
func goneAt(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string) string {
	address := ""
	if own := orgProviderConfig(orgCfg, providerID); own != nil {
		address = own.BaseURL
	}
	return strings.Join([]string{rc.Metadata["org_id"], providerID, address, model}, "\x00")
}

// passedOver is the provider's recent answer that the model of the attempt about to run
// is gone, when the request can try others first; nil when the provider is asked.
func (h *Handlers) passedOver(rc *models.RequestContext) *models.APIError {
	at := rc.Ended.At
	if !rc.Auto.PassOver || at == "" || rc.Auto.Passed[at] {
		return nil
	}
	known := h.goneModels.get(at, h.deprecationNow())
	if known == nil {
		return nil
	}
	if rc.Auto.Passed == nil {
		rc.Auto.Passed = map[string]bool{}
	}
	rc.Auto.Passed[at], rc.Auto.PassedOver = true, true
	return known
}

// failedStream is a stream that ended with err before its first chunk.
func failedStream(err error) (<-chan models.StreamChunk, <-chan error) {
	chunks, errs := make(chan models.StreamChunk), make(chan error, 1)
	errs <- err
	close(errs)
	close(chunks)
	return chunks, errs
}

// allowPassingOver lets the attempts of an auto request leave out a model that is gone,
// when the request moves on from such an answer and chain has a model to move on to.
func (h *Handlers) allowPassingOver(rc *models.RequestContext, orgCfg *tenant.OrgConfig, fo *routing.Failover, chain []string) {
	rc.Auto.PassOver = rc.Metadata["auto_model"] != "" && len(chain) > 0 &&
		shouldTryModelFallback(fo, rc, orgCfg, &models.APIError{Status: http.StatusNotFound, UpstreamStatus: http.StatusNotFound,
			ProviderStatus: http.StatusNotFound, Type: models.ErrTypeInvalidRequest, Code: "model_not_found", Message: "The model does not exist"})
}

// fallbackTries is what a request tries after its first attempt: its plan, auto's further
// models, and at last every model that was passed over. Without a plan it tries nothing.
func fallbackTries(rc *models.RequestContext, chain []string) iter.Seq[string] {
	return func(yield func(string) bool) {
		if len(chain) == 0 {
			return
		}
		var again []string
		passed := func(model string) {
			if rc.Auto.PassedOver {
				again, rc.Auto.PassedOver = append(again, model), false
			}
		}
		passed(rc.Metadata["auto_model"])
		for _, model := range slices.Concat(chain, rc.Auto.More) {
			if !yield(model) {
				return
			}
			passed(model)
		}
		for _, model := range again {
			if !yield(model) {
				return
			}
		}
	}
}
