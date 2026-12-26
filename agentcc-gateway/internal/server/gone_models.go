package server

import (
	"crypto/sha256"
	"errors"
	"iter"
	"maps"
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
	goneFor = 10 * time.Minute
	// How many answers are kept for one organization, and for all. A model beyond them is
	// asked for each time.
	maxGoneOfOne  = 200
	maxGoneModels = 10_000
)

// goneModels is the provider's last answer for each model that it said is gone, by
// organization and EndedModel.At. The zero value is empty.
type goneModels struct {
	mu     sync.Mutex
	answer map[string]map[string]goneAnswer
	swept  time.Time
}

type goneAnswer struct {
	until time.Time
	err   models.APIError
}

func (g *goneModels) get(at string, now time.Time) *models.APIError {
	g.mu.Lock()
	defer g.mu.Unlock()
	known, ok := g.answer[goneOrg(at)][at]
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
	org := goneOrg(at)
	if err == nil {
		delete(g.answer[org], at)
		return
	}
	all := g.sweep(now)
	kept := g.answer[org]
	if _, again := kept[at]; !again && (len(kept) >= maxGoneOfOne || all >= maxGoneModels) {
		return
	}
	if kept == nil {
		if g.answer == nil {
			g.answer = map[string]map[string]goneAnswer{}
		}
		kept = map[string]goneAnswer{}
		g.answer[org] = kept
	}
	kept[at] = goneAnswer{until: now.Add(goneFor), err: inShort(said)}
}

// sweep takes out, once a minute, what is past its time, and counts what is left.
func (g *goneModels) sweep(now time.Time) int {
	due, all := now.Sub(g.swept) >= time.Minute, 0
	if due {
		g.swept = now
	}
	for org, kept := range g.answer {
		if due {
			maps.DeleteFunc(kept, func(_ string, known goneAnswer) bool { return !now.Before(known.until) })
		}
		if len(kept) == 0 {
			delete(g.answer, org)
		}
		all += len(kept)
	}
	return all
}

// inShort is said with the parts that decide what comes next and the start of its text,
// as copies: a part of a string keeps the whole of it.
func inShort(said *models.APIError) models.APIError {
	start := func(text string, most int) string {
		return strings.Clone(strings.ToValidUTF8(text[:min(len(text), most)], ""))
	}
	return models.APIError{
		Status: said.Status, ProviderStatus: said.ProviderStatus, UpstreamStatus: said.UpstreamStatus,
		Type: start(said.Type, 64), Code: start(said.Code, 64), Message: start(said.Message, 500),
	}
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
// one organization or of one key, so it is kept for them: a new key asks again.
func goneAt(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string) string {
	address, key := "", ""
	if own := orgProviderConfig(orgCfg, providerID); own != nil {
		address, key = own.BaseURL, own.APIKey
	}
	what := sha256.Sum256([]byte(strings.Join([]string{providerID, address, key, model}, "\x00")))
	return rc.Metadata["org_id"] + "\x00" + string(what[:])
}

// goneOrg is the organization of an EndedModel.At.
func goneOrg(at string) string {
	org, _, _ := strings.Cut(at, "\x00")
	return org
}

// passedOver is the provider's recent answer that the model of the attempt about to run
// is gone, when the request can try others first; nil when the provider is asked.
func (h *Handlers) passedOver(rc *models.RequestContext) *models.APIError {
	at := rc.Ended.At
	if rc.Auto.PassOver == nil || at == "" || rc.Auto.Passed[at] {
		return nil
	}
	known := h.goneModels.get(at, h.deprecationNow())
	if known == nil || !rc.Auto.PassOver(known) {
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
// when chain has a model to move on to and the request moves on from the kept answer.
func (h *Handlers) allowPassingOver(rc *models.RequestContext, orgCfg *tenant.OrgConfig, fo *routing.Failover, chain []string) {
	rc.Auto.PassOver = nil
	if rc.Metadata["auto_model"] != "" && len(chain) > 0 {
		rc.Auto.PassOver = func(known *models.APIError) bool { return shouldTryModelFallback(fo, rc, orgCfg, known) }
	}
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
