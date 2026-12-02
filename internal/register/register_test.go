package register

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

type stubCtrl struct {
	mu    sync.Mutex
	pins  []string
	alive []string
	paths []string
}

func (s *stubCtrl) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/providers/proxies/hub", func(w http.ResponseWriter, r *http.Request) {
		proxies := make([]map[string]any, 0, len(s.alive))
		for _, n := range s.alive {
			proxies = append(proxies, map[string]any{"name": n, "alive": true})
		}
		json.NewEncoder(w).Encode(map[string]any{"proxies": proxies})
	})
	mux.HandleFunc("/proxies/", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		json.NewDecoder(r.Body).Decode(&body)
		s.mu.Lock()
		s.pins = append(s.pins, r.URL.Path+"="+body["name"].(string))
		s.mu.Unlock()
		w.Write([]byte("{}"))
	})
	mux.HandleFunc("/connections", func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, `{"connections":[]}`)
	})
	return mux
}

func newTestServer(t *testing.T) (*Server, string) {
	t.Helper()
	ctrl := &stubCtrl{alive: []string{"VG-JP-1", "VG-US-2"}}
	srv := httptest.NewServer(ctrl.handler())
	t.Cleanup(srv.Close)
	state := filepath.Join(t.TempDir(), "register.json")
	s := New(Options{State: state, API: srv.URL, Ports: []int{7911, 7912}, Bind: "127.0.0.1"})
	s.SetLogSink(func(string) {})
	s.logSink = func(string) {}
	return s, state
}

func call(s *Server, path string) (int, map[string]any) {
	rec := httptest.NewRecorder()
	s.ServeHTTP(rec, httptest.NewRequest("GET", path, nil))
	var body map[string]any
	json.Unmarshal(rec.Body.Bytes(), &body)
	return rec.Code, body
}

func TestRegisterRotateDelete(t *testing.T) {
	s, state := newTestServer(t)
	code, body := call(s, "/register?uid=a")
	if code != 200 || body["port"].(float64) < 7911 {
		t.Fatalf("register code=%d body=%v", code, body)
	}
	if !strings.HasSuffix(body["proxy"].(string), ":7911") && !strings.HasSuffix(body["proxy"].(string), ":7912") {
		t.Fatalf("proxy=%v", body["proxy"])
	}
	data, err := os.ReadFile(state)
	if err != nil || !strings.Contains(string(data), "\n \"a\": {") {
		t.Fatalf("state not indent=1 sorted: %q err=%v", data, err)
	}
	code, body = call(s, "/register?uid=a")
	if code != 200 || body["note"] != "already registered" {
		t.Fatalf("repeat code=%d body=%v", code, body)
	}
	code, body = call(s, "/rotate?uid=a")
	if code != 200 || body["killed_idle_conns"].(float64) != 0 {
		t.Fatalf("rotate code=%d body=%v", code, body)
	}
	code, body = call(s, "/delete?uid=nope")
	if code != 200 || body["deleted"] != false {
		t.Fatalf("delete unknown code=%d body=%v", code, body)
	}
	code, _ = call(s, "/delete?uid=a")
	if code != 200 {
		t.Fatalf("delete code=%d", code)
	}
	code, body = call(s, "/nodes")
	if code != 200 || body["count"].(float64) != 2 {
		t.Fatalf("nodes code=%d body=%v", code, body)
	}
	code, body = call(s, "/status")
	if code != 200 || body["count"].(float64) != 0 {
		t.Fatalf("status code=%d body=%v", code, body)
	}
}

func TestUIDRequiredAndExhaustion(t *testing.T) {
	s, _ := newTestServer(t)
	if code, _ := call(s, "/register"); code != 400 {
		t.Fatalf("uid required code=%d", code)
	}
	call(s, "/register?uid=a")
	call(s, "/register?uid=b")
	code, body := call(s, "/register?uid=c")
	if code != 503 || body["error"] != "all ports taken" {
		t.Fatalf("exhaustion code=%d body=%v", code, body)
	}
}

func TestNodeNotExist(t *testing.T) {
	s, _ := newTestServer(t)
	call(s, "/register?uid=a")
	code, body := call(s, "/node?uid=a&name=VG-XX-9")
	if code != 404 || !strings.Contains(body["error"].(string), "node not exist") {
		t.Fatalf("code=%d body=%v", code, body)
	}
}

func TestStateRoundTrip(t *testing.T) {
	s, state := newTestServer(t)
	call(s, "/register?uid=a")
	os.WriteFile(state, bytes.ReplaceAll(mustRead(t, state), []byte(`"a"`), []byte(`"z"`)), 0o600)
	s2 := New(Options{State: state, API: s.opt.API, Ports: []int{7911, 7912}, Bind: "127.0.0.1"})
	s2.logSink = func(string) {}
	if err := s2.load(); err != nil {
		t.Fatal(err)
	}
	if len(s2.SortedUIDs()) != 1 || s2.SortedUIDs()[0] != "z" {
		t.Fatalf("uids=%v", s2.SortedUIDs())
	}
}

func mustRead(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}
