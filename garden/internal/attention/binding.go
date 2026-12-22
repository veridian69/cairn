package attention

import (
	"crypto/hmac"
	"crypto/sha256"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/google/uuid"
)

// machineIDFile is a variable only so that tests can stand in for another host.
var machineIDFile = "/etc/machine-id"

var machineIDFormat = regexp.MustCompile(`^[0-9a-f]{32}$`)

// homeBinding names this host and this home: the machine ID and the resolved path of the home. It
// is confidential and never leaves the process; only boundConsumer uses it.
//
// Two homes with the same path on machines or containers with the same machine ID, or none, have
// the same binding. If one is a copy of the other with its run/ directory, they count as one home.
//
// Nothing that can change for an unchanged home belongs here, because a restart would then be
// refused until the old lease expires. That leaves out the host name (a container may get a new
// one at each start), the device number (it can change at each boot) and the inode (overlayfs and
// FUSE can change it). The inode would not tell containers apart either: a home from an image and
// a volume mounted as the home have the same one in each container.
func homeBinding(dir string) (string, error) {
	path, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return "", err
	}
	return machineID() + "\x00" + path, nil
}

// machineID returns the systemd machine ID, or nothing when the host has no settled one.
func machineID() string {
	file, err := os.Open(machineIDFile)
	if err != nil {
		return ""
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, 64))
	if err != nil {
		return ""
	}
	id := strings.TrimSpace(string(raw))
	if !machineIDFormat.MatchString(id) {
		return ""
	}
	return id
}

// boundConsumer derives the consumer that this host and home present. The key is random and stays
// in the consumer record, so the gateway, which sees the consumer, cannot test guesses of the
// binding against it.
func boundConsumer(key uuid.UUID, binding string) string {
	mac := hmac.New(sha256.New, key[:])
	_, _ = mac.Write([]byte("cairn garden consumer v1\x00" + binding))
	id := uuid.UUID(mac.Sum(nil)[:16])
	id[6] = id[6]&0x0f | 0x80 // version 8, a custom UUID
	id[8] = id[8]&0x3f | 0x80 // RFC 9562 variant
	return id.String()
}
