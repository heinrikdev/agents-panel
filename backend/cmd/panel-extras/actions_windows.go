package main

import (
	"bufio"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf16"
	"unsafe"

	"crypto/sha256"
	"encoding/hex"
	"github.com/brushknight/agents-deck/backend/internal/accounts"
	"github.com/brushknight/agents-deck/backend/internal/claude"
	"github.com/brushknight/agents-deck/backend/internal/daemon"
	"github.com/brushknight/agents-deck/backend/internal/paths"
	"github.com/brushknight/agents-deck/backend/internal/store"
)

type request struct {
	Path  string            `json:"path"`
	Query map[string]string `json:"query"`
	Body  struct {
		ID     string `json:"id"`
		Name   string `json:"name"`
		Text   string `json:"text"`
		Create bool   `json:"create"`
	} `json:"body"`
}

type savedSession struct {
	claude.SessionInfo
	account  accounts.Account
	external bool
}

func listSessions(folder, query string, scan []accounts.Account) []savedSession {
	var out []savedSession
	seen := map[string]bool{}
	for _, a := range scan {
		items, _ := claude.ScanSessions(a.ProjectsDir())
		for _, s := range items {
			if seen[s.ID] || (folder != "" && !strings.EqualFold(projectName(s.Cwd), folder)) ||
				(query != "" && !strings.Contains(strings.ToLower(s.Title()+" "+s.LastPrompt+" "+s.Cwd), strings.ToLower(query))) {
				continue
			}
			seen[s.ID] = true
			out = append(out, savedSession{SessionInfo: s, account: a})
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Modified.After(out[j].Modified) })
	return out
}

func projectsRoot() string {
	if root := os.Getenv("AGENTS_PANEL_PROJECTS"); root != "" {
		return root
	}
	home, _ := os.UserHomeDir()
	for _, name := range []string{"projetos", "Projects"} {
		root := filepath.Join(home, name)
		if info, err := os.Stat(root); err == nil && info.IsDir() {
			return root
		}
	}
	return filepath.Join(home, "Projects")
}

func projectName(cwd string) string {
	part, err := filepath.Rel(projectsRoot(), cwd)
	if err != nil || part == "." || part == ".." || strings.HasPrefix(part, ".."+string(filepath.Separator)) {
		return ""
	}
	return strings.Split(part, string(filepath.Separator))[0]
}

func sessionRow(s savedSession) map[string]any {
	return map[string]any{"id": s.ID, "title": s.Title(), "folder": s.Cwd, "branch": s.Branch, "lastPrompt": s.LastPrompt, "modified": s.Modified.Unix()}
}

func selectedAccount() string {
	data, _ := os.ReadFile(filepath.Join(paths.Data(), "panel-account"))
	id := strings.TrimSpace(string(data))
	if id == "codex" {
		return id
	}
	if _, ok := accounts.Find(strings.TrimPrefix(id, "claude:")); ok {
		return id
	}
	return "claude:" + accounts.Default().Name
}

func selectAccount(id string) error {
	if id == "codex" {
		if daemon.LookPathLogin("codex") == "" {
			return errors.New("Codex is unavailable in this Windows account")
		}
	} else if _, ok := accounts.Find(strings.TrimPrefix(id, "claude:")); !strings.HasPrefix(id, "claude:") || !ok {
		return errors.New("unknown account")
	}
	if err := paths.Ensure(); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(paths.Data(), "panel-account"), []byte(id), 0600)
}

func psLiteral(s string) string { return "'" + strings.ReplaceAll(s, "'", "''") + "'" }

// Start a separate console. Arguments are PowerShell literals, including
// paths and session IDs, so a project name cannot become a shell command.
func openTerminal(cwd, tool string, account accounts.Account, args ...string) error {
	executable := daemon.LookPathLogin(tool)
	if executable == "" {
		return fmt.Errorf("%s is unavailable in this Windows account", tool)
	}
	script := "& " + psLiteral(executable)
	for _, arg := range args {
		script += " " + psLiteral(arg)
	}
	if _, err := os.Stat(cwd); err != nil {
		return fmt.Errorf("project folder unavailable: %w", err)
	}
	words := utf16.Encode([]rune(script))
	data := make([]byte, len(words)*2)
	for i, word := range words {
		binary.LittleEndian.PutUint16(data[i*2:], word)
	}
	powershell, err := exec.LookPath("powershell.exe")
	if err != nil {
		return err
	}
	app, err := syscall.UTF16PtrFromString(powershell)
	if err != nil {
		return err
	}
	command, err := syscall.UTF16PtrFromString(syscall.EscapeArg(powershell) +
		" -NoProfile -NoExit -EncodedCommand " + base64.StdEncoding.EncodeToString(data))
	if err != nil {
		return err
	}
	dir, err := syscall.UTF16PtrFromString(cwd)
	if err != nil {
		return err
	}
	env := claude.ConfigEnv(os.Environ(), account.ConfigDir())
	sort.Slice(env, func(i, j int) bool {
		return strings.ToUpper(env[i]) < strings.ToUpper(env[j])
	})
	block := utf16.Encode([]rune(strings.Join(env, "\x00") + "\x00\x00"))
	// Let Windows supply console handles. os/exec supplies NUL handles
	// when its streams are unset, which breaks interactive Claude input.
	var startup syscall.StartupInfo
	startup.Cb = uint32(unsafe.Sizeof(startup))
	var process syscall.ProcessInformation
	const createNewConsole = 0x00000010
	if err := syscall.CreateProcess(app, command, nil, nil, false,
		createNewConsole|syscall.CREATE_UNICODE_ENVIRONMENT, &block[0], dir,
		&startup, &process); err != nil {
		return err
	}
	_ = syscall.CloseHandle(process.Thread)
	_ = syscall.CloseHandle(process.Process)
	return nil
}

type transcriptLine struct {
	Type      string    `json:"type"`
	Timestamp time.Time `json:"timestamp"`
	Sidechain bool      `json:"isSidechain"`
	Meta      bool      `json:"isMeta"`
	Message   struct {
		Content json.RawMessage `json:"content"`
		Stop    string          `json:"stop_reason"`
	} `json:"message"`
}

func scanTranscript(path string, visit func(transcriptLine)) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	scan := bufio.NewScanner(file)
	scan.Buffer(make([]byte, 64<<10), 16<<20)
	for scan.Scan() {
		var line transcriptLine
		if json.Unmarshal(scan.Bytes(), &line) == nil && !line.Meta && !line.Sidechain && (line.Type == "user" || line.Type == "assistant") {
			visit(line)
		}
	}
	return scan.Err()
}

func chatPage(path string, query map[string]string) (map[string]any, error) {
	msgs := []map[string]any{}
	err := scanTranscript(path, func(line transcriptLine) {
		var text string
		if json.Unmarshal(line.Message.Content, &text) != nil {
			var parts []struct {
				Type string
				Text string
			}
			if json.Unmarshal(line.Message.Content, &parts) == nil {
				for _, part := range parts {
					if part.Type == "text" {
						if text != "" {
							text += "\n"
						}
						text += part.Text
					}
				}
			}
		}
		if strings.TrimSpace(text) != "" {
			msgs = append(msgs, map[string]any{"role": line.Type, "text": text, "ts": line.Timestamp})
		}
	})
	if err != nil {
		return nil, err
	}
	end := len(msgs)
	if before, err := strconv.Atoi(query["before"]); err == nil {
		end = min(max(0, before), end)
	}
	start := max(0, end-100)
	if from, err := strconv.Atoi(query["from"]); err == nil {
		start = min(max(0, from), end)
	}
	return map[string]any{"messages": msgs[start:end], "start": start, "end": end, "more": start > 0}, nil
}

func deckSession(id string) (savedSession, error) {
	raw, err := daemonRequest("GET", "/local/agents", nil)
	if err != nil {
		return savedSession{}, err
	}
	var rows []struct {
		SessionID string `json:"sessionId"`
		Agent     struct {
			ID       string
			Tool     string
			External bool
			App      string
		}
	}
	if err := json.Unmarshal(raw, &rows); err != nil {
		return savedSession{}, err
	}
	for _, row := range rows {
		if row.Agent.ID == id && row.Agent.Tool == "claude" {
			for _, s := range listSessions("", "", accounts.List()) {
				if s.ID == row.SessionID {
					s.external = row.Agent.External && row.Agent.App == ""
					return s, nil
				}
			}
		}
	}
	return savedSession{}, errors.New("this agent has no Claude transcript")
}

func sessionPath(s savedSession) (string, error) {
	path, ok := claude.FindTranscript([]string{s.account.ProjectsDir()}, s.Cwd, s.ID)
	if !ok {
		return "", errors.New("session transcript unavailable")
	}
	return path, nil
}

func handle(r request) (any, error) {
	ok := map[string]any{"id": ""}
	switch r.Path {
	case "/v1/projects":
		entries, _ := os.ReadDir(projectsRoot())
		var items []map[string]any
		for _, e := range entries {
			if !e.IsDir() || strings.HasPrefix(e.Name(), ".") {
				continue
			}
			info, err := e.Info()
			if err != nil {
				continue
			}
			items = append(items, map[string]any{"name": e.Name(), "changed": info.ModTime().Unix()})
		}
		return map[string]any{"projects": items}, nil
	case "/v1/search", "/v1/sessions":
		items := []map[string]any{}
		for _, s := range listSessions(r.Query["folder"], r.Query["q"], accounts.List()) {
			items = append(items, sessionRow(s))
		}
		return map[string]any{"sessions": items}, nil
	case "/v1/accounts/use":
		return ok, selectAccount(r.Body.ID)
	case "/v1/new":
		name := r.Body.Name
		if name == "" || name == "." || name == ".." || filepath.Base(name) != name || strings.ContainsAny(name, `:\/<>|?*"`) {
			return nil, errors.New("choose a project folder")
		}
		path := filepath.Join(projectsRoot(), name)
		if r.Body.Create {
			if err := os.MkdirAll(projectsRoot(), 0700); err != nil {
				return nil, err
			}
			if err := os.Mkdir(path, 0700); err != nil {
				return nil, err
			}
		}
		id := selectedAccount()
		if id == "codex" {
			return ok, openTerminal(path, "codex", accounts.Account{})
		}
		account, _ := accounts.Find(strings.TrimPrefix(id, "claude:"))
		sid := store.NewUUID()
		return launchClaude(path, account, "--session-id", sid)
	case "/v1/resume":
		for _, s := range listSessions("", "", accounts.List()) {
			if s.ID == r.Body.ID {
				if err := ensureClosed(s); err != nil {
					return nil, err
				}
				return launchClaude(s.Cwd, s.account, "--resume", s.ID)
			}
		}
		return nil, errors.New("session not found")
	case "/v1/prompt":
		if strings.TrimSpace(r.Body.Text) == "" {
			return nil, errors.New("enter a message")
		}
		if session, lookup := deckSession(r.Body.ID); lookup == nil && session.external {
			return ok, sendToClaudeConsole(session, r.Body.Text)
		}
		_, err := daemonRequest("POST", "/v1/agents/"+url.PathEscape(r.Body.ID)+"/prompt", map[string]string{"text": r.Body.Text, "mode": "queue"})
		return ok, err
	case "/v1/focus":
		_, err := daemonRequest("POST", "/v1/agents/"+url.PathEscape(r.Body.ID)+"/focus", nil)
		return ok, err
	}
	if id, yes := strings.CutPrefix(r.Path, "/v1/sessions/"); yes {
		for _, s := range listSessions("", "", accounts.List()) {
			if s.ID == id {
				return sessionRow(s), nil
			}
		}
	}
	if id, yes := strings.CutPrefix(r.Path, "/v1/chat/"); yes {
		s, err := deckSession(id)
		if err != nil {
			return nil, err
		}
		path, err := sessionPath(s)
		if err != nil {
			return nil, err
		}
		return chatPage(path, r.Query)
	}
	return nil, errors.New("this action is unavailable in the Windows panel")
}

func runRequest() {
	var r request
	var result any
	err := json.NewDecoder(io.LimitReader(os.Stdin, 1<<20)).Decode(&r)
	if err == nil {
		result, err = handle(r)
	}
	if err != nil {
		result = map[string]string{"error": err.Error()}
	}
	_ = json.NewEncoder(os.Stdout).Encode(result)
}

func panelExtras(state json.RawMessage, mac map[string]any) map[string]any {
	active := selectedAccount()
	view := []map[string]any{}
	var ai map[string]any
	add := func(id, kind, name, color string) {
		usage := accountUsage(state, kind, name)
		account := map[string]any{"id": id, "kind": kind, "name": name, "color": color, "active": id == active, "usage": usage, "plan": usage["plan"]}
		if week, ok := usage["week"].(map[string]any); ok {
			account["week"] = week["percent"]
		}
		view = append(view, account)
		if id == active {
			ai = usage
		}
	}
	for _, account := range accounts.List() {
		add("claude:"+account.Name, "claude", account.Name, account.Color)
	}
	if daemon.LookPathLogin("codex") != "" {
		add("codex", "codex", "", "ink")
	}
	return map[string]any{"mac": mac, "ai": ai, "accounts": view}
}

type timeSpan struct{ start, end time.Time }

// Count the union of intervals between Claude events so simultaneous
// conversations do not add the same wall-clock time more than once.
func workedToday() map[string]any {
	now := time.Now()
	day := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, now.Location())
	cache := filepath.Join(paths.Data(), "panel-worked.json")
	if info, err := os.Stat(cache); err == nil && time.Since(info.ModTime()) < time.Minute && !info.ModTime().Before(day) {
		if data, err := os.ReadFile(cache); err == nil {
			var value map[string]any
			if json.Unmarshal(data, &value) == nil {
				return value
			}
		}
	}
	var intervals []timeSpan
	sessions := 0
	seen := map[string]bool{}
	for _, a := range accounts.List() {
		files, _ := filepath.Glob(filepath.Join(a.ProjectsDir(), "*", "*.jsonl"))
		for _, path := range files {
			id := filepath.Base(path)
			info, err := os.Stat(path)
			if err != nil || info.ModTime().Before(day) || seen[id] {
				continue
			}
			seen[id] = true
			var previous time.Time
			initial := len(intervals)
			add := func(end time.Time) {
				if previous.IsZero() || end.Before(day) || end.Sub(previous) > 10*time.Minute {
					return
				}
				start := previous
				if start.Before(day) {
					start = day
				}
				if end.After(now) {
					end = now
				}
				if end.After(start) {
					intervals = append(intervals, timeSpan{start, end})
				}
			}
			_ = scanTranscript(path, func(row transcriptLine) {
				if row.Timestamp.IsZero() || row.Timestamp.Before(day.Add(-10*time.Minute)) {
					return
				}
				add(row.Timestamp)
				previous = row.Timestamp
				if row.Type == "assistant" && row.Message.Stop == "end_turn" {
					previous = time.Time{}
				}
			})
			add(now)
			if len(intervals) > initial {
				sessions++
			}
		}
	}
	sort.Slice(intervals, func(i, j int) bool { return intervals[i].start.Before(intervals[j].start) })
	var total time.Duration
	var end time.Time
	result := map[string]any{"sessions": sessions}
	for i, span := range intervals {
		if i == 0 {
			result["first"] = span.start.Unix()
		}
		start := span.start
		if end.After(start) {
			start = end
		}
		if span.end.After(start) {
			total += span.end.Sub(start)
			end = span.end
		}
	}
	result["seconds"] = int64(total / time.Second)
	if data, err := json.Marshal(result); err == nil && paths.Ensure() == nil {
		_ = os.WriteFile(cache, data, 0600)
	}
	return result
}

var attachConsole = kernel.NewProc("AttachConsole")
var freeConsole = kernel.NewProc("FreeConsole")
var writeConsoleInput = kernel.NewProc("WriteConsoleInputW")

// INPUT_RECORD with the KEY_EVENT_RECORD union member and Win32 alignment.
type keyRecord struct {
	event, padding                          uint16
	down                                    int32
	repeat, virtualKey, scanCode, character uint16
	control                                 uint32
}

func sendToClaudeConsole(s savedSession, text string) error {
	text = strings.Join(strings.Fields(text), " ")
	if text == "" || len(text) > 4000 {
		return errors.New("enter a message up to 4000 bytes")
	}
	if strings.ContainsAny(text, "\x00\x1b") {
		return errors.New("message contains a control character")
	}
	executable, err := exec.LookPath("claude")
	if err != nil {
		return err
	}
	live, ok := claude.ActiveSessions(executable, s.account.ConfigDir(), []string{s.account.ProjectsDir()}, nil)
	if !ok {
		return errors.New("Claude could not identify the session's Windows console")
	}
	for _, session := range live {
		if session.SessionID != s.ID || session.PID <= 0 || session.Background {
			continue
		}
		if session.Busy || session.Blocked {
			return errors.New("wait until Claude finishes the current turn")
		}
		if r, _, _ := attachConsole.Call(uintptr(session.PID)); r == 0 {
			return errors.New("Claude's console is unavailable")
		}
		defer freeConsole.Call()
		input, err := syscall.CreateFile(syscall.StringToUTF16Ptr("CONIN$"), syscall.GENERIC_WRITE,
			syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE, nil, syscall.OPEN_EXISTING, 0, 0)
		if err != nil {
			return err
		}
		defer syscall.CloseHandle(input)
		var events []keyRecord
		add := func(ch, vk, scan uint16) {
			for _, down := range []int32{1, 0} {
				events = append(events, keyRecord{event: 1, down: down, repeat: 1, virtualKey: vk, scanCode: scan, character: ch})
			}
		}
		for _, ch := range utf16.Encode([]rune(text)) {
			add(ch, 0, 0)
		}
		add('\r', 0x0d, 0x1c)
		var written uint32
		r, _, err := writeConsoleInput.Call(uintptr(input), uintptr(unsafe.Pointer(&events[0])), uintptr(len(events)), uintptr(unsafe.Pointer(&written)))
		if r == 0 {
			return err
		}
		if written != uint32(len(events)) {
			return errors.New("Windows accepted only part of the message")
		}
		return nil
	}
	return errors.New("open the conversation in its Windows console first")
}

func ensureClosed(s savedSession) error {
	for _, live := range claude.LiveSessions(nil) {
		if live.SessionID == s.ID {
			return errors.New("this session is already open in a terminal")
		}
	}
	return nil
}

func pendingLaunches() string {
	return filepath.Join(paths.Data(), "panel-launches")
}

func launchClaude(cwd string, account accounts.Account, flag, sid string) (map[string]any, error) {
	dir := pendingLaunches()
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	marker := filepath.Join(dir, sid)
	if err := os.WriteFile(marker, nil, 0600); err != nil {
		return nil, err
	}
	if err := openTerminal(cwd, "claude", account, flag, sid); err != nil {
		_ = os.Remove(marker)
		return nil, err
	}
	sum := sha256.Sum256([]byte("claude-live:" + sid))
	return map[string]any{"id": "l" + hex.EncodeToString(sum[:])[:5]}, nil
}

// Claude may wait for workspace trust before appearing in live discovery.
// Keep checking on refresh, even when the daemon uses manual session discovery.
func joinPendingLaunches() bool {
	dir := pendingLaunches()
	entries, _ := os.ReadDir(dir)
	if len(entries) == 0 {
		return false
	}
	raw, err := daemonRequest("GET", "/v1/live", nil)
	if err != nil {
		return false
	}
	var live struct {
		Sessions []daemon.LiveCandidate `json:"sessions"`
	}
	if json.Unmarshal(raw, &live) != nil {
		return false
	}
	candidates := make(map[string]bool, len(live.Sessions))
	for _, candidate := range live.Sessions {
		candidates[candidate.SessionID] = candidate.OnBoard
	}
	joined := false
	for _, entry := range entries {
		info, err := entry.Info()
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		sid := entry.Name()
		marker := filepath.Join(dir, sid)
		if time.Since(info.ModTime()) > 30*time.Minute {
			_ = os.Remove(marker)
			continue
		}
		onBoard, found := candidates[sid]
		if !found {
			continue
		}
		if !onBoard {
			if _, err := daemonRequest("POST", "/v1/live/"+url.PathEscape(sid)+"/add", nil); err != nil {
				continue
			}
			joined = true
		}
		_ = os.Remove(marker)
	}
	return joined
}
