// Package register is the shared-mihomo register API: uid -> port, random
// live-node pin, rotate/node/delete. Ported from shared-mihomo/api/register.py.
package register

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand/v2"
	"net"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Options carry the Python env defaults.
type Options struct {
	State     string
	API       string
	APIHost   string
	Ports     []int
	Bind      string
	Port      int
	ReqGrace  float64
	RespGrace float64
}

// Client is one registered uid.
type Client struct {
	Port  int     `json:"port"`
	Node  string  `json:"node,omitempty"`
	Added float64 `json:"added,omitempty"`
}

type tracker struct {
	lastDown float64
	down     int64
}

// Server is the register API.
type Server struct {
	opt     Options
	mu      sync.Mutex
	state   map[string]Client
	idle    map[string]*tracker
	client  *http.Client
	logSink func(string)
	now     func() time.Time
	rand    *rand.Rand
}

// New builds the API; state defaults to the shipped register.json.
func New(opt Options) *Server {
	if opt.State == "" {
		opt.State = "register.json"
	}
	if opt.API == "" {
		opt.API = "http://127.0.0.1:7910"
	}
	if opt.APIHost == "" {
		opt.APIHost = strings.SplitN(strings.TrimPrefix(opt.API, "http://"), ":", 2)[0]
	}
	if len(opt.Ports) == 0 {
		opt.Ports = rangeInts(7911, 7951)
	}
	if opt.Bind == "" {
		opt.Bind = "127.0.0.1"
	}
	if opt.Port == 0 {
		opt.Port = 8095
	}
	if opt.RespGrace == 0 {
		opt.RespGrace = 15
	}
	if opt.ReqGrace == 0 {
		opt.ReqGrace = 30
	}
	return &Server{opt: opt, state: map[string]Client{}, idle: map[string]*tracker{},
		client:  &http.Client{Timeout: 20 * time.Second},
		logSink: func(s string) { fmt.Println(s) },
		now:     time.Now, rand: rand.New(rand.NewPCG(uint64(time.Now().UnixNano()), 0x9e3779b97f4a7c15))}
}

func rangeInts(a, b int) []int {
	out := make([]int, 0, b-a)
	for i := a; i < b; i++ {
		out = append(out, i)
	}
	return out
}

// Run loads state, starts the idle tracker, and serves forever.
func (s *Server) Run() error {
	if err := s.load(); err != nil {
		s.log("state load failed:", err)
	}
	go s.idleTracker()
	s.log(fmt.Sprintf("shared-mihomo register api on %s:%d", s.opt.Bind, s.opt.Port))
	srv := &http.Server{Addr: net.JoinHostPort(s.opt.Bind, strconv.Itoa(s.opt.Port)),
		Handler: s, ReadHeaderTimeout: 10 * time.Second}
	return srv.ListenAndServe()
}

func (s *Server) log(parts ...any) {
	s.logSink(time.Now().Format("[15:04:05]") + " " + fmt.Sprint(parts...))
}

// SetLogSink replaces stdout logging (tests).
func (s *Server) SetLogSink(f func(string)) { s.logSink = f }

// SetNow injects the clock (tests).
func (s *Server) SetNow(f func() time.Time) { s.now = f }

func (s *Server) load() error {
	data, err := os.ReadFile(s.opt.State)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return nil
	}
	return json.Unmarshal(data, &s.state)
}

func (s *Server) save() error {
	data, err := json.MarshalIndent(s.state, "", " ")
	if err != nil {
		return err
	}
	tmp := s.opt.State + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, s.opt.State)
}

// ctrl performs one controller call; PUT when payload != nil.
func (s *Server) ctrl(path string, payload any, method string) (map[string]any, error) {
	var body []byte
	if payload != nil {
		var err error
		body, err = json.Marshal(payload)
		if err != nil {
			return nil, err
		}
		method = "PUT"
	}
	if method == "" {
		method = http.MethodGet
	}
	req, err := http.NewRequest(method, s.opt.API+path, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var out map[string]any
	dec := json.NewDecoder(resp.Body)
	if err := dec.Decode(&out); err != nil {
		return map[string]any{}, nil
	}
	return out, nil
}

func (s *Server) nodes() ([]map[string]any, error) {
	d, err := s.ctrl("/providers/proxies/hub", nil, "")
	if err != nil {
		return nil, err
	}
	raw, _ := d["proxies"].([]any)
	out := make([]map[string]any, 0, len(raw))
	for _, item := range raw {
		if m, ok := item.(map[string]any); ok {
			out = append(out, m)
		}
	}
	return out, nil
}

func (s *Server) nodeNames() ([]string, error) {
	nodes, err := s.nodes()
	if err != nil {
		return nil, err
	}
	out := make([]string, 0, len(nodes))
	for _, n := range nodes {
		out = append(out, fmt.Sprint(n["name"]))
	}
	return out, nil
}

func (s *Server) pin(port int, name string, aliveOnly bool) (string, error) {
	nodes, err := s.nodes()
	if err != nil {
		return "", err
	}
	names := make([]string, 0, len(nodes))
	alive := make([]string, 0, len(nodes))
	for _, n := range nodes {
		nm := fmt.Sprint(n["name"])
		names = append(names, nm)
		if isTrue(n["alive"]) {
			alive = append(alive, nm)
		}
	}
	if len(alive) == 0 {
		alive = names
	}
	var pick string
	if name != "" {
		pick = name
		found := false
		for _, n := range names {
			if n == name {
				found = true
				break
			}
		}
		if !found {
			return "", fmt.Errorf("node not exist: %s", name)
		}
	} else {
		if len(alive) == 0 {
			return "", errors.New("no provider nodes")
		}
		pick = alive[s.rand.IntN(len(alive))]
	}
	if _, err := s.ctrl("/proxies/p"+strconv.Itoa(port), map[string]any{"name": pick}, ""); err != nil {
		return "", err
	}
	return pick, nil
}

func isTrue(v any) bool {
	switch x := v.(type) {
	case bool:
		return x
	case string:
		return x == "true"
	case float64:
		return x != 0
	}
	return false
}

func (s *Server) idleTracker() {
	for {
		now := s.now().UnixNano()
		live := map[string]struct {
			up, down int64
		}{}
		if d, err := s.ctrl("/connections", nil, ""); err == nil {
			if conns, ok := d["connections"].([]any); ok {
				for _, item := range conns {
					c, ok := item.(map[string]any)
					if !ok {
						continue
					}
					id := fmt.Sprint(c["id"])
					live[id] = struct {
						up, down int64
					}{num(c["upload"]), num(c["download"])}
				}
			}
			s.mu.Lock()
			for id, c := range live {
				tr, ok := s.idle[id]
				if !ok || tr.down != c.down {
					s.idle[id] = &tracker{lastDown: float64(now), down: c.down}
				}
			}
			for id := range s.idle {
				if _, ok := live[id]; !ok {
					delete(s.idle, id)
				}
			}
		}
	}
}

func num(v any) int64 {
	switch x := v.(type) {
	case float64:
		return int64(x)
	case int64:
		return x
	case string:
		n, _ := strconv.ParseInt(x, 10, 64)
		return n
	case json.Number:
		n, _ := x.Int64()
		return n
	}
	return 0
}

// killIdle closes idle keep-alive connections on one listener after a rotate.
// download climbing => live stream, never killed; down==0 => request in
// flight or nothing sent yet, protected.
func (s *Server) killIdle(port int) int {
	d, err := s.ctrl("/connections", nil, "")
	if err != nil {
		return 0
	}
	conns, _ := d["connections"].([]any)
	now := float64(s.now().UnixNano())
	killed := 0
	for _, item := range conns {
		c, ok := item.(map[string]any)
		if !ok {
			continue
		}
		md, _ := c["metadata"].(map[string]any)
		if fmt.Sprint(md["specialProxy"]) != "p"+strconv.Itoa(port) {
			continue
		}
		id := fmt.Sprint(c["id"])
		up, down := num(c["upload"]), num(c["download"])
		tr, ok := s.idle[id]
		if !ok || down == 0 {
			continue
		}
		idle := (now - tr.lastDown) / 1e9
		_ = up
		if idle < s.opt.RespGrace {
			continue
		}
		if _, err := s.ctrl("/connections/"+id, nil, http.MethodDelete); err != nil {
			s.log(fmt.Sprintf("port %d: close conn %s failed: %v", port, id, err))
			continue
		}
		killed++
		s.log(fmt.Sprintf("port %d: closed idle conn %s (download idle %.0fs)", port, id, idle))
	}
	return killed
}

// ServeHTTP implements the GET/POST route table.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	uid := strings.TrimSpace(q.Get("uid"))
	s.mu.Lock()
	defer s.mu.Unlock()
	switch r.URL.Path {
	case "/nodes":
		names, err := s.nodeNames()
		if err != nil {
			s.send(w, 502, map[string]any{"error": reprErr(err)})
			return
		}
		s.send(w, 200, map[string]any{"count": len(names), "nodes": names})
	case "/status":
		out := map[string]any{}
		for k, v := range s.state {
			out[k] = map[string]any{"port": v.Port, "node": v.Node, "added": v.Added}
		}
		s.send(w, 200, map[string]any{"count": len(out), "clients": out})
	default:
		if uid == "" {
			s.send(w, 400, map[string]any{"error": "uid required"})
			return
		}
		switch r.URL.Path {
		case "/register":
			s.register(w, uid)
		case "/rotate":
			s.rotate(w, uid)
		case "/node":
			s.pinNode(w, uid, q.Get("name"))
		case "/delete":
			s.delete(w, uid)
		default:
			s.send(w, 404, map[string]any{"error": "no such path"})
		}
	}
}

func (s *Server) register(w http.ResponseWriter, uid string) {
	if c, ok := s.state[uid]; ok {
		s.send(w, 200, map[string]any{"uid": uid, "port": c.Port,
			"note": "already registered", "proxy": s.proxyAddr(c.Port)})
		return
	}
	used := map[int]bool{}
	for _, c := range s.state {
		used[c.Port] = true
	}
	free := make([]int, 0, len(s.opt.Ports))
	for _, p := range s.opt.Ports {
		if !used[p] {
			free = append(free, p)
		}
	}
	if len(free) == 0 {
		s.send(w, 503, map[string]any{"error": "all ports taken", "count": len(s.state)})
		return
	}
	port := free[s.rand.IntN(len(free))]
	node, err := s.pin(port, "", true)
	if err != nil {
		s.send(w, 404, map[string]any{"error": err.Error()})
		return
	}
	s.state[uid] = Client{Port: port, Node: node, Added: float64(s.now().UnixNano()) / 1e9}
	_ = s.save()
	s.log(fmt.Sprintf("%s: -> port %d, node %s", uid, port, node))
	s.send(w, 200, map[string]any{"uid": uid, "port": port, "node": node,
		"proxy": s.proxyAddr(port), "controller": s.opt.API})
}

func (s *Server) rotate(w http.ResponseWriter, uid string) {
	c, ok := s.state[uid]
	if !ok {
		s.notRegistered(w, uid)
		return
	}
	node, err := s.pin(c.Port, "", true)
	if err != nil {
		s.send(w, 404, map[string]any{"error": err.Error()})
		return
	}
	c.Node = node
	s.state[uid] = c
	_ = s.save()
	s.log(fmt.Sprintf("%s: rotate -> %s", uid, node))
	killed := s.killIdle(c.Port)
	s.send(w, 200, map[string]any{"uid": uid, "port": c.Port, "node": node,
		"killed_idle_conns": killed})
}

func (s *Server) pinNode(w http.ResponseWriter, uid, name string) {
	c, ok := s.state[uid]
	if !ok {
		s.notRegistered(w, uid)
		return
	}
	node, err := s.pin(c.Port, name, true)
	if err != nil {
		s.send(w, 404, map[string]any{"error": err.Error()})
		return
	}
	c.Node = node
	s.state[uid] = c
	_ = s.save()
	s.send(w, 200, map[string]any{"uid": uid, "port": c.Port, "node": node,
		"killed_idle_conns": s.killIdle(c.Port)})
}

func (s *Server) delete(w http.ResponseWriter, uid string) {
	if _, ok := s.state[uid]; !ok {
		s.send(w, 200, map[string]any{"deleted": false})
		return
	}
	delete(s.state, uid)
	_ = s.save()
	s.log(uid + ": deleted")
	s.send(w, 200, map[string]any{"deleted": true})
}

func (s *Server) notRegistered(w http.ResponseWriter, uid string) {
	s.send(w, 404, map[string]any{"error": "not registered", "uid": uid})
}

func (s *Server) proxyAddr(port int) string {
	return fmt.Sprintf("http://%s:%d", s.opt.APIHost, port)
}

func (s *Server) send(w http.ResponseWriter, code int, obj any) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(obj)
	body := bytes.TrimRight(buf.Bytes(), "\n")
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(code)
	w.Write(body)
}

func reprErr(err error) string {
	return err.Error()
}

// SortedUIDs lists state keys (tests, status debugging).
func (s *Server) SortedUIDs() []string {
	out := make([]string, 0, len(s.state))
	for k := range s.state {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}
