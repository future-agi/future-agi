package bedrock

import (
	"context"
	"encoding/base64"
	"fmt"
	"io"
	"net/http"
	"runtime/debug"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/room"
)

const (
	// maxNamedFilesBytes is the most that the files of one request have together, as
	// the base64 text that goes to Bedrock. InvokeModel takes no larger body:
	// https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_InvokeModel.html
	maxNamedFilesBytes = 25_000_000

	// memoryOfNamedFiles is the memory for each byte of that text until the request
	// is ready to be sent. From then on only the request holds it, once.
	memoryOfNamedFiles = 5
)

// namedFilesRoom is the memory for the files of all requests: an eighth of the Go
// memory limit, and at least what one request can need.
var namedFilesRoom = sync.OnceValue(func() *room.Room {
	return room.New(debug.SetMemoryLimit(-1)/8, maxNamedFilesBytes*memoryOfNamedFiles)
})

// namedFiles loads the files that one request names by address.
type namedFiles struct {
	ctx   context.Context
	share *room.Share
	size  int64 // of the base64 text of the files so far
	taken int64 // the part of a size that the share has room for
	err   error // why the request cannot be sent, nil when it can
}

func newNamedFiles(ctx context.Context) *namedFiles {
	return &namedFiles{ctx: ctx, share: namedFilesRoom().Share(admission.Caller(ctx))}
}

// sent gives back the room that only the preparation of the request needed.
func (f *namedFiles) sent() { f.share.Keep(f.size) }

func (f *namedFiles) close() { f.share.Close() }

// image is the block of an image part, nil when the image cannot be sent. Claude on
// Bedrock takes images as base64 only, so one with an address is loaded.
func (f *namedFiles) image(address string) *bedrockContentBlock {
	if !strings.HasPrefix(address, "http://") && !strings.HasPrefix(address, "https://") {
		return convertImageToBedrock(address)
	}
	mediaType, data, err := f.load(address)
	if err != nil {
		return nil
	}
	return &bedrockContentBlock{Type: "image", Source: &imageSource{Type: "base64", MediaType: mediaType, Data: data}}
}

// load returns the media type and the base64 text of the file at address. An error is
// about this file alone unless f.err is set.
func (f *namedFiles) load(address string) (mediaType, data string, err error) {
	for f.err == nil {
		file := &namedFile{files: f}
		mediaType, err = file.download(address)
		if err == nil {
			f.size += int64(file.text.Len())
			return mediaType, file.text.String(), nil
		}
		if f.err == nil && f.ctx.Err() != nil {
			f.err = models.ErrGatewayTimeout("bedrock: the files of the request were not loaded in time")
		}
		// The server may have ended a download that waited for room. The next try has it.
		if !file.waited {
			return "", "", err
		}
	}
	return "", "", f.err
}

// namedFile is one download. It writes the file to text as base64.
type namedFile struct {
	files  *namedFiles
	text   strings.Builder
	bytes  int64
	waited bool
}

func (n *namedFile) download(address string) (mediaType string, err error) {
	req, err := http.NewRequestWithContext(n.files.ctx, http.MethodGet, address, nil)
	if err != nil {
		return "", fmt.Errorf("downloading file: %w", err)
	}
	resp, err := sharedDownloadClient.Do(req)
	if err != nil {
		return "", fmt.Errorf("downloading file: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("downloading file: HTTP %d", resp.StatusCode)
	}

	text := base64.NewEncoder(base64.StdEncoding, &n.text)
	if _, err := io.Copy(io.MultiWriter(n, text), resp.Body); err != nil {
		return "", fmt.Errorf("reading file: %w", err)
	}
	_ = text.Close()

	mediaType, _, _ = strings.Cut(resp.Header.Get("Content-Type"), ";")
	if mediaType = strings.TrimSpace(mediaType); mediaType == "" {
		mediaType = inferMediaType(address)
	}
	return mediaType, nil
}

// Write gets the room for p before p is kept.
func (n *namedFile) Write(p []byte) (int, error) {
	f := n.files
	n.bytes += int64(len(p))
	size := f.size + int64(base64.StdEncoding.EncodedLen(int(n.bytes)))
	if size > maxNamedFilesBytes {
		f.err = &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "request_too_large",
			Message: fmt.Sprintf("bedrock: the files that the request names by address are together larger than %d bytes, the most that Bedrock accepts", maxNamedFilesBytes/4*3),
		}
		return 0, f.err
	}
	if size > f.taken {
		waited, err := f.share.Take(f.ctx, (size-f.taken)*memoryOfNamedFiles)
		n.waited = n.waited || waited
		if err != nil {
			return 0, err
		}
		f.taken = size
	}
	return len(p), nil
}
