package batch

import (
	"context"
	"encoding/json"
	"fmt"
)

// notStoredMessage is the error of an item whose answer the shared store did
// not take or has lost (notStored), or that has no JSON form.
const notStoredMessage = "the answer of this item could not be stored; the item ran, and its cost is as shown"

// keptError is the most of an error text that stays in memory beside the JSON.
const keptError = 1 << 10

// keepJSON makes r its JSON, which is what is stored and what a get sends, and
// what Summary counts. The answer itself, which can take more memory than its
// JSON, goes, and so does a long error text. The rest stays, so that an item
// without an answer has its JSON again when the store loses it (notStored).
func (r *Result) keepJSON() {
	text, err := json.Marshal(r)
	if err != nil {
		r.fail(notStoredMessage)
		text, _ = json.Marshal(r) // it was the answer that has no JSON form
	}
	r.text, r.Response = text, nil
	if len(r.Error) > keptError {
		r.Error = ""
	}
}

// fail makes r the error message. What its item cost stays.
func (r *Result) fail(message string) {
	r.Status, r.Error, r.Response, r.text = "error", message, nil, nil
}

func (r *Result) json() ([]byte, error) {
	if r.text != nil {
		return r.text, nil
	}
	return json.Marshal(r)
}

// endStatus is the status of a batch that ended as status: one that completed
// with only failed items has failed.
func endStatus(status string, failed, total int) string {
	if status == "completed" && total > 0 && failed == total {
		return "failed"
	}
	return status
}

// EachResult gives each the JSON of every result of b in turn, and returns the
// status and the summary that fit them. Stored results are read step by step,
// so that nobody holds all of them. The first step that needs a place among the
// large reads comes before the first result: until then an error can still be
// the whole answer. After it, an error means that results are missing.
func (b *Batch) EachResult(ctx context.Context, each func(text []byte) error) (status string, s Summary, err error) {
	b.mu.Lock()
	status = b.Status
	own := append([]*Result(nil), b.Results...)
	b.mu.Unlock()
	s.CostKnown = true
	var ready [][]byte
	for from := 0; from < b.Total; {
		var texts map[int][]byte
		next := b.Total
		if b.stored != nil {
			if texts, next, err = b.stored.step(ctx, from); err != nil {
				return "", s, err
			}
		}
		for i := from; i < next; i++ {
			text := texts[i]
			if text == nil {
				r := &Result{Index: i, Status: "pending"}
				if i < len(own) && !own[i].inStore {
					r = own[i]
				}
				if text, err = r.json(); err != nil {
					return "", s, err
				}
			}
			if err := s.add(text); err != nil {
				return "", s, err
			}
			ready = append(ready, text)
		}
		first := from == 0
		if from = next; first && from < b.Total {
			continue
		}
		for _, text := range ready {
			if err := each(text); err != nil {
				return "", s, err
			}
		}
		ready = nil
	}
	return endStatus(status, s.Failed, b.Total), s, nil
}

// add counts the result that text is the JSON of.
func (s *Summary) add(text []byte) error {
	var r struct {
		Result
		Response unread `json:"response"` // can be large, and nothing in it counts
	}
	if err := json.Unmarshal(text, &r); err != nil {
		return fmt.Errorf("%w: %w", ErrStateUnavailable, errDecodeResult)
	}
	switch r.Status {
	case "success":
		s.Completed++
	case "error":
		s.Failed++
		if r.Billable {
			s.BillableFailedRequests++
		}
	case "cancelled":
		s.Cancelled++
	}
	if !r.CostKnown {
		s.UnpricedRequests++
		s.CostKnown = false
	}
	s.TotalCost += r.Cost
	s.TotalInputTokens += r.InputTokens
	s.TotalOutputTokens += r.OutputTokens
	return nil
}

// unread passes over a JSON value.
type unread struct{}

func (*unread) UnmarshalJSON([]byte) error { return nil }
