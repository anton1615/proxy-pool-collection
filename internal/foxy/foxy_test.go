package foxy

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/anton1615/proxy-pool-collection/internal/store"
)

func newTestPool(t *testing.T) *Pool {
	t.Helper()
	dir := t.TempDir()
	opt := Options{PoolDir: dir, DB: filepath.Join(dir, "db.sqlite"),
		APIHost: "127.0.0.1", BindHost: "127.0.0.1", FoxyBin: "/bin/true", ReadyTimeout: 300 * time.Millisecond}
	p, err := New(opt)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { p.Close() })
	return p
}

func TestStatusCountsAccounts(t *testing.T) {
	p := newTestPool(t)
	ins := []Account{
		{Token: "t1", State: "free", QuotaLeft: 10},
		{Token: "t2", State: "assigned"},
		{Token: "t3", State: "dead"},
		{Token: "t4", State: "quarantined"},
	}
	for _, a := range ins {
		_ = p.db.Do(func(conn *sql.DB) error {
			_, err := conn.Exec("INSERT INTO accounts(token,state,quota_left) VALUES(?,?,?)",
				a.Token, a.State, a.QuotaLeft)
			return err
		})
	}
	rec := httptest.NewRecorder()
	p.route(rec, httptest.NewRequest("GET", "/status", nil))
	if rec.Code != 200 {
		t.Fatalf("code=%d", rec.Code)
	}
	var body struct {
		Instances []any `json:"instances"`
		Accounts  struct {
			Total, Free, Assigned, Dead, Quarantined int
		} `json:"accounts"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body.Accounts.Total != 4 || body.Accounts.Free != 1 ||
		body.Accounts.Dead != 1 || body.Accounts.Quarantined != 1 {
		t.Fatalf("accounts=%+v", body.Accounts)
	}
	if body.Instances == nil {
		t.Fatal("instances must be a list")
	}
}

func TestSubYAMLShape(t *testing.T) {
	p := newTestPool(t)
	p.inst["u1"] = &Instance{UID: "u1", PublicPort: 20001}
	got := p.subscription("u1")
	for _, want := range []string{"proxies:\n", "type: socks5", "port: 20001",
		"foxyvpn-u1", "rules:\n  - MATCH,foxyvpn\n"} {
		if !contains(got, want) {
			t.Fatalf("subscription missing %q:\n%s", want, got)
		}
	}
	if p.subscription("nope") != "proxies:\nproxy-groups:\n  - name: foxyvpn\n    type: select\n    proxies:\nrules:\n  - MATCH,foxyvpn\n" {
		t.Fatalf("unknown uid must render empty: %q", p.subscription("nope"))
	}
}

func TestRegisterPersistsAndReuses(t *testing.T) {
	p := newTestPool(t)
	p.mu.Lock()
	in := &Instance{UID: "u1", CreatedAt: 1, PublicPort: p.nextPortLocked("public_port", 20000),
		InternalPort: p.nextPortLocked("internal_port", 30000)}
	if err := p.putStored(in); err != nil {
		t.Fatal(err)
	}
	p.mu.Unlock()
	if got := p.storedInstance("u1"); got == nil || got.PublicPort != in.PublicPort {
		t.Fatalf("stored=%+v", got)
	}
	p.inst = map[string]*Instance{}
	path := filepath.Join(p.opt.PoolDir, "u1.txt")
	os.Remove(path)
	if _, err := p.register("u1", "", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("pool file not written: %v", err)
	}
}

func TestTokenGuardRedirect(t *testing.T) {
	p := newTestPool(t)
	p.opt.UIToken = "secret"
	rec := httptest.NewRecorder()
	p.route(rec, httptest.NewRequest("GET", "/secret", nil))
	if rec.Code != http.StatusFound || rec.Header().Get("Location") != "/secret/" {
		t.Fatalf("code=%d loc=%q", rec.Code, rec.Header().Get("Location"))
	}
	rec = httptest.NewRecorder()
	p.route(rec, httptest.NewRequest("GET", "/", nil))
	if rec.Code != 404 {
		t.Fatalf("root must be hidden, code=%d", rec.Code)
	}
}

func contains(s, sub string) bool {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}

var _ = store.FoxySchema

func TestSpawnReapsExitedBackend(t *testing.T) {
	p := newTestPool(t)
	p.opt.FoxyBin = "/bin/true"
	in := &Instance{UID: "reap", Tokens: []string{"tok"}, PublicPort: 20001, InternalPort: 30001}
	p.mu.Lock()
	ok := p.spawnLocked(in, in.Tokens, "test")
	backend := in.backend
	p.mu.Unlock()
	if ok {
		t.Fatal("a backend that exits cannot be ready")
	}
	select {
	case <-backend.Done():
	case <-time.After(2 * time.Second):
		t.Fatal("Done never closed: child was not reaped")
	}
}
