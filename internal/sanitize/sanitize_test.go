package sanitize

import (
	"os"
	"path/filepath"
	"testing"
)

func writeFile(t *testing.T, root, rel, body string) {
	t.Helper()
	p := filepath.Join(root, rel)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestFirstPartyPrivateLiteralFlagged(t *testing.T) {
	root := t.TempDir()
	writeFile(t, root, "webui/config.json", `{"listen": "100.101.102.103"}`)
	hits, err := Scan(root)
	if err != nil {
		t.Fatal(err)
	}
	if len(hits) != 1 || hits[0].Kind != "private-ip" {
		t.Fatalf("hits=%v", hits)
	}
}

func TestVendoredRemovedSymbolFlagged(t *testing.T) {
	root := t.TempDir()
	writeFile(t, root, "pools/urn-pool/x.py", "SOURCE = 'proxycheck'\n")
	hits, err := Scan(root)
	if err != nil {
		t.Fatal(err)
	}
	if len(hits) != 1 || hits[0].Kind != "removed-source-symbol" {
		t.Fatalf("hits=%v", hits)
	}
}

func TestVendoredAllowlistedLiteralPasses(t *testing.T) {
	root := t.TempDir()
	writeFile(t, root, "pools/urn-pool/x.py", "NET = '100.64.0.0/10'\n")
	hits, err := Scan(root)
	if err != nil {
		t.Fatal(err)
	}
	if len(hits) != 0 {
		t.Fatalf("hits=%v", hits)
	}
}

func TestDocsAndTestsSkipped(t *testing.T) {
	root := t.TempDir()
	writeFile(t, root, "docs/note.md", "100.64.1.2\n")
	writeFile(t, root, "tests/x.py", "sesame-1\n")
	hits, err := Scan(root)
	if err != nil {
		t.Fatal(err)
	}
	if len(hits) != 0 {
		t.Fatalf("hits=%v", hits)
	}
}
