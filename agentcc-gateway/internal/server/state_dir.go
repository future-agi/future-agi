package server

import (
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// The share of the state folder that each kind of state may take, in percent:
// one kind that is full never leaves another without room.
const (
	filesStatePercent     = 50
	responsesStatePercent = 20
	batchesStatePercent   = 10
)

// UseStateDir keeps uploaded files, stored responses and batches in root, so
// that they survive a restart. Call it after New and before Start, on a gateway
// without Redis.
func (s *Server) UseStateDir(root *statedir.Root) error {
	filesDir, err := root.Dir("files", filesStatePercent)
	if err != nil {
		return err
	}
	responsesDir, err := root.Dir("responses", responsesStatePercent)
	if err != nil {
		return err
	}
	retention := s.cfg.Batches.Retention(true)
	batchesPath, batchesBytes := root.Share("batches", batchesStatePercent)
	batches, err := batch.OpenDiskStore(batchesPath, batchesBytes, retention)
	if err != nil {
		return err
	}
	s.handlers.fileStore = files.NewDirStore(filesDir)
	s.handlers.responsesStore = responses.NewDirStore(responsesDir, responses.DefaultResponseTTL)
	s.batchProcessor.Stop()
	s.batchProcessor = s.newBatchProcessor(nil, batch.WithDiskStore(batches), batch.WithRetention(retention))
	return nil
}
