// Package sanitize ports scripts/sanitize_scan.py: first-party shipped files
// may not carry credentials, private infra literals, or removed source symbols.
package sanitize

import (
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// Hit is one violation.
type Hit struct {
	Path    string
	Line    int
	Kind    string
	Snippet string
}

type rule struct {
	kind string
	re   *regexp.Regexp
}

var rules = []rule{
	{"private-ip", regexp.MustCompile(`\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b`)},
	{"private-ip", regexp.MustCompile(`\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b`)},
	{"tailnet", regexp.MustCompile(`(?i)\b[a-z0-9-]+\.ts\.net\b`)},
	{"token-prefix", regexp.MustCompile(`\b(?:tskey-|ibk_|sk-[A-Za-z0-9]{20,})`)},
	{"opaque-token", regexp.MustCompile(`(?i)(?:^|[^A-Za-z0-9])([A-Fa-f0-9]{40})(?:[^A-Za-z0-9]|$)`)},
	{"pem", regexp.MustCompile(`-----BEGIN (?:CERTIFICATE|PRIVATE KEY|RSA PRIVATE KEY|OPENSSH PRIVATE KEY)-----`)},
	{"removed-source-symbol", regexp.MustCompile(`\b(?:GIAMPING_|_aes_cbc_decrypt|_giamping_message|parse_gp_record|parse_gp_config|adsid|serversse|serversgp|hub-gpcfg|proxycheck|scamalytics)\b`)},
	{"internal-host", regexp.MustCompile(`(?i)\b(?:sesame-1|oracle-tailscale|instabox-\d|sprite@|ubuntu@)\b`)},
}

// contractSymbols are names the Go port must keep because they are external
// contracts (file names, source endpoints, provider APIs) frozen by R19. They
// are allowed only in first-party internal/ Go code; vendored copies still hit.
var contractSymbols = map[string]bool{
	"serversse": true, "serversgp": true, "hub-gpcfg": true,
	"proxycheck": true, "scamalytics": true,
}

var upstreamAllowlist = regexp.MustCompile(`100\.100\.100\.101|100\.64\.0\.0/10|pool-host\.example\.ts\.net|"seedphrase"|"password"|Environment=PUBLIC_HOST=|BUILD_COMMIT`)

var firstPartyTop = map[string]bool{
	"webui": true, "shared-mihomo": true, "windscribe-host-webui": true, "scripts": true, "docker": true,
}

var firstPartyFiles = map[string]bool{"README.md": true, "LICENSE": true, ".gitignore": true}

var skipTop = map[string]bool{"docs": true, "tests": true, "graphify-out": true, "dist": true}

func isFirstParty(rel string) bool {
	if strings.HasPrefix(filepath.ToSlash(rel), "pools/") {
		return false
	}
	parts := strings.Split(rel, string(filepath.Separator))
	return firstPartyTop[parts[0]] || firstPartyFiles[rel]
}

// Scan walks root and returns unallowed hits. The sanitize package itself is
// skipped because its rule table always matches its own literals.
func Scan(root string) ([]Hit, error) {
	var hits []Hit
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		name := d.Name()
		if d.IsDir() {
			if name == ".git" || name == "__pycache__" || name == ".venv" || name == "node_modules" {
				return fs.SkipDir
			}
			rel, _ := filepath.Rel(root, path)
			if skipTop[rel] {
				return fs.SkipDir
			}
			return nil
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return nil
		}
		if skipTop[strings.Split(filepath.ToSlash(rel), "/")[0]] {
			return nil
		}
		if strings.HasPrefix(filepath.ToSlash(rel), "internal/sanitize/") || name == "sanitize_scan.py" {
			return nil
		}
		info, err := d.Info()
		if err != nil || !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 {
			return nil
		}
		text, err := os.ReadFile(path)
		if err != nil {
			return nil
		}
		if len(text) > 8192 && strings.ContainsRune(string(text[:8192]), 0) {
			return nil // binary build artifact
		}
		first := isFirstParty(rel)
		for _, r := range rules {
			for _, m := range r.re.FindAllIndex(text, -1) {
				start := m[0]
				if r.kind == "opaque-token" && len(m) > 2 {
					start = m[2]
				}
				line := 1 + strings.Count(string(text[:start]), "\n")
				snip := string(text[m[0]:m[1]])
				if len(snip) > 60 {
					snip = snip[:60]
				}
				ctxStart := m[0] - 80
				if ctxStart < 0 {
					ctxStart = 0
				}
				ctxEnd := m[1] + 80
				if ctxEnd > len(text) {
					ctxEnd = len(text)
				}
				context := string(text[ctxStart:ctxEnd])
				if !first {
					goPort := strings.HasPrefix(filepath.ToSlash(rel), "internal/") &&
						strings.HasSuffix(name, ".go")
					if r.kind == "removed-source-symbol" && goPort && contractSymbols[snip] {
						continue
					}
					switch r.kind {
					case "removed-source-symbol", "pem", "token-prefix":
						hits = append(hits, Hit{rel, line, r.kind, snip})
					case "opaque-token":
						if strings.Contains(context, "BUILD_COMMIT") {
							continue
						}
						if !upstreamAllowlist.MatchString(context) {
							hits = append(hits, Hit{rel, line, r.kind, snip})
						}
					default:
						if !upstreamAllowlist.MatchString(context) {
							hits = append(hits, Hit{rel, line, r.kind, snip})
						}
					}
					continue
				}
				hits = append(hits, Hit{rel, line, r.kind, snip})
			}
		}
		return nil
	})
	return hits, err
}

// Format renders hits in the Python scanner's shape.
func Format(hits []Hit) string {
	var b strings.Builder
	for _, h := range hits {
		fmt.Fprintf(&b, "%s:%d: %s: %q\n", h.Path, h.Line, h.Kind, h.Snippet)
	}
	return b.String()
}
