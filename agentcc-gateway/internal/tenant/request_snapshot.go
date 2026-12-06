package tenant

import "context"

type requestSnapshotKey struct{}

// WithConfigSnapshot gives the delegated request an isolated, read-only view
// of the addressed org. Readers still have to resolve their authenticated org
// ID; a snapshot never supplies an identity. Published configs are immutable.
func WithConfigSnapshot(ctx context.Context, orgID string, cfg *OrgConfig) context.Context {
	snapshot := NewStore()
	snapshot.configs[orgID] = cfg
	return context.WithValue(ctx, requestSnapshotKey{}, snapshot)
}

// ForRequest returns the live store unless the dispatcher pinned a snapshot.
func (s *Store) ForRequest(ctx context.Context) *Store {
	if s != nil && ctx != nil {
		if pinned, ok := ctx.Value(requestSnapshotKey{}).(*Store); ok {
			return pinned
		}
	}
	return s
}
