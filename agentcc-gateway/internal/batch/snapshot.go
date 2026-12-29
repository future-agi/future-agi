package batch

import (
	"encoding/json"
	"sort"
	"time"
)

// Snapshot is a batch without its results (EachResult). It is deliberately
// credential-free. It is also safe to serialize
// concurrently with processing or repeated cancellation/readback.
type Snapshot struct {
	ID          string     `json:"batch_id"`
	Status      string     `json:"status"`
	ErrorCode   string     `json:"error_code,omitempty"`
	OrgID       string     `json:"org_id"`
	KeyID       string     `json:"key_id,omitempty"`
	Total       int        `json:"total"`
	MaxConc     int        `json:"max_concurrency"`
	CreatedAt   time.Time  `json:"created_at"`
	CompletedAt *time.Time `json:"completed_at,omitempty"`
	ExpiresAt   *time.Time `json:"expires_at,omitempty"`
}

func (b *Batch) Snapshot() Snapshot {
	b.mu.Lock()
	defer b.mu.Unlock()
	return Snapshot{ID: b.ID, Status: b.Status, ErrorCode: b.ErrorCode, OrgID: b.OrgID, KeyID: b.KeyID, Total: b.Total, MaxConc: b.MaxConc, CreatedAt: b.CreatedAt, CompletedAt: b.CompletedAt, ExpiresAt: b.ExpiresAt}
}
func (b *Batch) MarshalJSON() ([]byte, error) { return json.Marshal(b.Snapshot()) }

// Counts are the item tallies that get and a listing report, also while a batch
// runs: completed counts the items that succeeded, failed those that ran without
// success, cancelled every item that never ran.
type Counts struct {
	Completed int `json:"completed"`
	Failed    int `json:"failed"`
	Cancelled int `json:"cancelled"`
}

// Counts are b's items that have ended so far.
func (b *Batch) Counts() Counts {
	return Counts{Completed: int(b.completed.Load()), Failed: int(b.failed.Load()), Cancelled: int(b.cancelled.Load())}
}

// ListRow is one batch in a GET /-/batches listing, in either mode (733
// add.13(3)): identity, progress and timestamps only. It has no field for
// results, request bodies, prompt text or max_concurrency, so neither listing
// can carry them; get (Snapshot) keeps its own contract.
type ListRow struct {
	ID          string     `json:"batch_id"`
	Status      string     `json:"status"`
	ErrorCode   string     `json:"error_code,omitempty"`
	OrgID       string     `json:"org_id"`
	KeyID       string     `json:"key_id"`
	Total       int        `json:"total"`
	Counts      Counts     `json:"counts"`
	CreatedAt   time.Time  `json:"created_at"`
	CompletedAt *time.Time `json:"completed_at,omitempty"`
	ExpiresAt   *time.Time `json:"expires_at,omitempty"`

	keyPrint string // see submittedBy
}

// Inventory is every org's batches this replica runs, sorted by id. The
// admin listing is ClusterInventory, which with a shared store also lists
// the other replicas' batches.
func (p *Processor) Inventory() []ListRow {
	return p.listRows(func(string) bool { return true })
}

// OrgInventory is Inventory for one org's caller: only batches whose OrgID is
// orgID, sorted by id. An empty orgID lists nothing, so a batch without an
// org is never anyone's.
func (p *Processor) OrgInventory(orgID string) []ListRow {
	if orgID == "" {
		return []ListRow{}
	}
	return p.listRows(func(org string) bool { return org == orgID })
}

func (p *Processor) listRows(keep func(orgID string) bool) []ListRow {
	rows := []ListRow{}
	p.batches.Range(func(_, value any) bool {
		if row, ok := value.(*Batch).listRow(keep); ok {
			rows = append(rows, row)
		}
		return true
	})
	sort.Slice(rows, func(i, j int) bool { return rows[i].ID < rows[j].ID })
	return rows
}

// listRow reads b's row if keep accepts its org; the org check and the row's
// fields come from one locked read.
func (b *Batch) listRow(keep func(orgID string) bool) (ListRow, bool) {
	return b.rowIf(func() bool { return keep(b.OrgID) })
}

// rowIf reads b's row if accept, called with b's lock held, accepts b; the
// check and the row's fields come from one locked read.
func (b *Batch) rowIf(accept func() bool) (ListRow, bool) {
	b.mu.Lock()
	if !accept() {
		b.mu.Unlock()
		return ListRow{}, false
	}
	row := ListRow{ID: b.ID, Status: b.Status, ErrorCode: b.ErrorCode, OrgID: b.OrgID, KeyID: b.KeyID, Total: b.Total, CreatedAt: b.CreatedAt, keyPrint: b.keyPrint}
	if b.CompletedAt != nil {
		at := *b.CompletedAt
		row.CompletedAt = &at
	}
	if b.ExpiresAt != nil {
		at := *b.ExpiresAt
		row.ExpiresAt = &at
	}
	b.mu.Unlock()
	row.Counts = b.Counts()
	return row, true
}
