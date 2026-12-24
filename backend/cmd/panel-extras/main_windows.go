// panel-extras reads the Windows daemon and machine metrics for the panel.
// The Flutter app reads the result over a private subprocess pipe.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"syscall"
	"time"
	"unsafe"

	"github.com/brushknight/agents-deck/backend/internal/model"
	"github.com/brushknight/agents-deck/backend/internal/paths"
)

var (
	kernel       = syscall.NewLazyDLL("kernel32.dll")
	systemTimes  = kernel.NewProc("GetSystemTimes")
	memoryStatus = kernel.NewProc("GlobalMemoryStatusEx")
	diskSpace    = kernel.NewProc("GetDiskFreeSpaceExW")
)

type memory struct {
	Length, Load                                                          uint32
	Total, Free, TotalPage, FreePage, TotalVirtual, FreeVirtual, Extended uint64
}

func ticks() (idle, total uint64, ok bool) {
	var i, k, u syscall.Filetime
	r, _, _ := systemTimes.Call(uintptr(unsafe.Pointer(&i)), uintptr(unsafe.Pointer(&k)), uintptr(unsafe.Pointer(&u)))
	return filetime(i), filetime(k) + filetime(u), r != 0
}

func filetime(t syscall.Filetime) uint64 {
	return uint64(t.HighDateTime)<<32 | uint64(t.LowDateTime)
}

func metrics() map[string]any {
	mac := map[string]any{}
	i1, t1, ok1 := ticks()
	m := memory{Length: uint32(unsafe.Sizeof(memory{}))}
	if r, _, _ := memoryStatus.Call(uintptr(unsafe.Pointer(&m))); r != 0 {
		mac["mem"] = map[string]any{"used": m.Total - m.Free, "total": m.Total, "pressure": m.Load}
	}
	dir, err := syscall.UTF16PtrFromString(filepath.VolumeName(paths.Data()) + `\`)
	if err == nil {
		var available, total, free uint64
		if r, _, _ := diskSpace.Call(uintptr(unsafe.Pointer(dir)), uintptr(unsafe.Pointer(&available)),
			uintptr(unsafe.Pointer(&total)), uintptr(unsafe.Pointer(&free))); r != 0 {
			mac["disk"] = map[string]uint64{"free": available, "total": total}
		}
	}
	time.Sleep(200 * time.Millisecond)
	i2, t2, ok2 := ticks()
	if ok1 && ok2 && t2 > t1 && i2 >= i1 && i2-i1 <= t2-t1 {
		mac["cpu"] = 100 * float64(t2-t1-(i2-i1)) / float64(t2-t1)
	}
	return mac
}

func readState() (json.RawMessage, error) {
	dialer := &net.Dialer{}
	transport := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return dialer.DialContext(ctx, "unix", paths.Socket())
	}}
	defer transport.CloseIdleConnections()
	client := http.Client{Transport: transport, Timeout: 3 * time.Second}
	res, err := client.Get("http://localhost/v1/state")
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("agentctl returned HTTP %d", res.StatusCode)
	}
	var state json.RawMessage
	err = json.NewDecoder(res.Body).Decode(&state)
	return state, err
}

func claudeUsage(state json.RawMessage) map[string]any {
	var view struct {
		Limits []model.Limits `json:"limits"`
	}
	_ = json.Unmarshal(state, &view)
	var latest *model.Limits
	for i := range view.Limits {
		limit := &view.Limits[i]
		if limit.Tool == "claude" && (latest == nil || limit.AsOf.After(latest.AsOf)) {
			latest = limit
		}
	}
	if latest == nil {
		return nil
	}
	ai := map[string]any{"kind": "claude", "plan": latest.Plan}
	if !latest.AsOf.IsZero() {
		ai["asOf"] = latest.AsOf.Unix()
	}
	var models []map[string]any
	for _, window := range latest.Windows {
		if window.Reset {
			continue
		}
		usage := map[string]any{"percent": window.Used}
		if !window.ResetsAt.IsZero() {
			usage["resetsAt"] = window.ResetsAt
		}
		switch {
		case window.ID == "seven_day":
			ai["week"] = usage
		case window.Model != "":
			usage["name"] = window.Model
			models = append(models, usage)
		}
	}
	ai["models"] = models
	return ai
}

func main() {
	state, err := readState()
	reply := map[string]any{"extras": map[string]any{"mac": metrics(), "ai": claudeUsage(state)}}
	if err != nil {
		reply["problem"] = "Could not connect to the local agentctl service. Run agentctl serve."
	} else {
		reply["state"] = state
	}
	if err := json.NewEncoder(os.Stdout).Encode(reply); err != nil {
		os.Exit(1)
	}
}
