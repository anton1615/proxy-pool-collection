// Command ppc is the multi-call binary for the proxy pool collection.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"

	"github.com/anton1615/proxy-pool-collection/internal/foxy"
	"github.com/anton1615/proxy-pool-collection/internal/foxyclient"
	"github.com/anton1615/proxy-pool-collection/internal/genprovider"
	"github.com/anton1615/proxy-pool-collection/internal/mockup"
	"github.com/anton1615/proxy-pool-collection/internal/register"
	"github.com/anton1615/proxy-pool-collection/internal/sanitize"
	"github.com/anton1615/proxy-pool-collection/internal/webui"
	"github.com/anton1615/proxy-pool-collection/internal/ws"
)

const version = "0.1.0"

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	switch os.Args[1] {
	case "sanitize":
		root := "."
		if len(os.Args) > 2 {
			root = os.Args[2]
		}
		hits, err := sanitize.Scan(root)
		if err != nil {
			fmt.Fprintln(os.Stderr, "sanitize:", err)
			os.Exit(2)
		}
		if len(hits) > 0 {
			fmt.Fprint(os.Stderr, sanitize.Format(hits))
			fmt.Fprintf(os.Stderr, "sanitize_scan: %d unallowed hit(s)\n", len(hits))
			os.Exit(1)
		}
		fmt.Println("sanitize_scan: clean (first-party zero hits; vendored trees allowlisted)")
	case "foxy":
		runFoxy(os.Args[2:])
	case "ws":
		runWS(os.Args[2:])
	case "foxy-probe":
		runFoxyProbe(os.Args[2:])
	case "register":
		runRegister(os.Args[2:])
	case "gen-provider":
		runGenProvider(os.Args[2:])
	case "webui":
		runWebui(os.Args[2:])
	case "mock-upstream":
		port := 8080
		if len(os.Args) > 2 {
			if n, err := strconv.Atoi(os.Args[2]); err == nil {
				port = n
			}
		}
		if err := mockup.Run(port); err != nil {
			fmt.Fprintln(os.Stderr, "mock-upstream:", err)
			os.Exit(1)
		}
	case "version":
		fmt.Println(version)
	default:
		usage()
		os.Exit(2)
	}
}

func runFoxy(args []string) {
	fs := flag.NewFlagSet("foxy", flag.ExitOnError)
	var opt foxy.Options
	fs.StringVar(&opt.Pool, "pool", "", "alias for --auth-dir")
	fs.StringVar(&opt.PoolDir, "pool-dir", "", "state directory")
	fs.StringVar(&opt.DB, "db", "", "sqlite database path")
	fs.StringVar(&opt.FoxyBin, "foxyvpn", "", "foxyvpn client binary")
	fs.StringVar(&opt.APIHost, "api-host", "127.0.0.1", "API bind host")
	fs.StringVar(&opt.BindHost, "bind-host", "", "client bind host (default: detected)")
	fs.IntVar(&opt.APIPort, "api-port", 8080, "API port")
	fs.StringVar(&opt.UIToken, "ui-token", "", "UI path token")
	fs.IntVar(&opt.PublicBase, "public-port-base", 20000, "first client port")
	fs.IntVar(&opt.InternalBase, "internal-port-base", 30000, "first backend port")
	fs.StringVar(&opt.AuthDir, "auth-dir", "", "FxA credentials directory")
	fs.Parse(args)
	if opt.AuthDir == "" {
		opt.AuthDir = opt.Pool
	}
	if opt.BindHost == "" {
		opt.BindHost = foxy.DetectBindHost()
		if opt.BindHost == "" {
			fmt.Fprintln(os.Stderr, "foxy: no tailnet or LAN IPv4 found; pass --bind-host")
			os.Exit(2)
		}
	}
	pool, err := foxy.New(opt)
	if err != nil {
		fmt.Fprintln(os.Stderr, "foxy:", err)
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := pool.Run(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "foxy:", err)
		os.Exit(1)
	}
}

func runRegister(args []string) {
	fs := flag.NewFlagSet("register", flag.ExitOnError)
	state := fs.String("state", envOr("SHARED_MIHOMO_REG_STATE", "register.json"), "state file")
	api := fs.String("api", envOr("SHARED_MIHOMO_API", "http://127.0.0.1:7910"), "mihomo controller")
	bind := fs.String("bind", envOr("SHARED_MIHOMO_REG_BIND", "127.0.0.1"), "API bind")
	port := fs.Int("port", envInt("SHARED_MIHOMO_REG_PORT", 8095), "API port")
	base := fs.Int("port-base", envInt("SHARED_MIHOMO_PORT_BASE", 7911), "first proxy port")
	end := fs.Int("port-end", envInt("SHARED_MIHOMO_PORT_END", 7951), "proxy port end (exclusive)")
	fs.Parse(args)
	opt := register.Options{State: *state, API: *api, Bind: *bind, Port: *port,
		ReqGrace: envFloat("KILL_REQ_GRACE", 30), RespGrace: envFloat("KILL_RESP_GRACE", 15)}
	for p := *base; p < *end; p++ {
		opt.Ports = append(opt.Ports, p)
	}
	if err := register.New(opt).Run(); err != nil {
		fmt.Fprintln(os.Stderr, "register:", err)
		os.Exit(1)
	}
}

func runGenProvider(args []string) {
	fs := flag.NewFlagSet("gen-provider", flag.ExitOnError)
	opt := genprovider.Defaults()
	fs.StringVar(&opt.Source, "source", envOr("SHARED_MIHOMO_NODES", opt.Source), "hub node list")
	fs.StringVar(&opt.Out, "out", envOr("SHARED_MIHOMO_PROVIDER", opt.Out), "provider yaml")
	fs.StringVar(&opt.API, "api", envOr("SHARED_MIHOMO_API", opt.API), "mihomo controller")
	fs.StringVar(&opt.OVPN, "ovpn-template", envOr("SHARED_MIHOMO_OVPN_TEMPLATE", opt.OVPN), "openvpn template json")
	fs.StringVar(&opt.GPCfg, "gp-config", envOr("SHARED_MIHOMO_GPCFG", opt.GPCfg), "giamping shared config (SHARED_MIHOMO_GPCFG)")
	fs.Parse(args)
	// Always exit 0: a failed hook must not mark the hub unit failed.
	_ = genprovider.Generate(opt)
}

func runWS(args []string) {
	fs := flag.NewFlagSet("ws", flag.ExitOnError)
	base := fs.String("base", "", "pool state dir (default: cwd)")
	listen := fs.String("listen", "", "bind host (default: tailscale0 or loopback)")
	publicHost := fs.String("public-host", "", "host shown in socks/http links")
	port := fs.Int("port", 0, "API port (default 8094)")
	uiToken := fs.String("ui-token", "", "dashboard path token; empty disables UI")
	fs.Parse(args)
	opt := ws.DefaultOptions()
	if *base != "" {
		opt = withWSBase(opt, *base)
	}
	if *listen != "" {
		opt.BindHost = *listen
	}
	if *publicHost != "" {
		opt.PublicHost = *publicHost
	}
	if *port != 0 {
		opt.APIPort = *port
	}
	if *uiToken != "" {
		opt.UIToken = *uiToken
	}
	srv, err := ws.New(opt)
	if err != nil {
		fmt.Fprintln(os.Stderr, "ws:", err)
		os.Exit(1)
	}
	if err := srv.Run(); err != nil {
		fmt.Fprintln(os.Stderr, "ws:", err)
		os.Exit(1)
	}
}

func withWSBase(opt ws.Options, base string) ws.Options {
	opt.Base = base
	opt.StatePath = filepath.Join(base, "state.json")
	opt.Inbox = filepath.Join(base, "inbox")
	opt.AccDir = filepath.Join(base, "accounts")
	opt.Serverlist = filepath.Join(base, "serverlist.json")
	opt.Template = filepath.Join(base, "template.udp")
	opt.LogDir = filepath.Join(base, "logs")
	opt.ConfDir = filepath.Join(base, "conf")
	return opt
}

func runFoxyProbe(args []string) {
	fs := flag.NewFlagSet("foxy-probe", flag.ExitOnError)
	token := fs.String("token", "", "FxA session token (hex)")
	tokenFile := fs.String("token-file", "", "file with one token per line; first is used")
	guardian := fs.String("guardian", envOr("FOXYVPN_GUARDIAN", foxyclient.New().Guardian), "Guardian endpoint")
	fs.Parse(args)
	tok := foxyclient.SessionToken(*token)
	if tok == "" && *tokenFile != "" {
		data, err := os.ReadFile(*tokenFile)
		if err != nil {
			fmt.Fprintln(os.Stderr, "foxy-probe:", err)
			os.Exit(2)
		}
		for _, line := range strings.Split(string(data), "\n") {
			if t := foxyclient.SessionToken(line); t != "" {
				tok = t
				break
			}
		}
	}
	if tok == "" {
		fmt.Fprintln(os.Stderr, "foxy-probe: --token or --token-file required")
		os.Exit(2)
	}
	c := foxyclient.New()
	c.Guardian = *guardian
	access, err := c.OAuth(tok)
	if err != nil {
		fmt.Fprintln(os.Stderr, "foxy-probe:", err)
		os.Exit(1)
	}
	q, err := c.FetchQuota(access)
	if err != nil {
		fmt.Fprintln(os.Stderr, "foxy-probe:", err)
		os.Exit(1)
	}
	out, _ := json.Marshal(map[string]any{"quota_max": q.Max,
		"quota_left": q.Left, "quota_reset": q.Reset})
	fmt.Println(string(out))
}

func runWebui(args []string) {
	fs := flag.NewFlagSet("webui", flag.ExitOnError)
	config := fs.String("config", envOr("PPC_CONFIG", ""), "shell config json")
	root := fs.String("root", ".", "checkout root holding webui/ and shared-mihomo/")
	fs.Parse(args)
	if err := webui.New(*config, *root).Run(); err != nil {
		fmt.Fprintln(os.Stderr, "webui:", err)
		os.Exit(1)
	}
}

func envOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func envInt(key string, def int) int {
	if v, err := strconv.Atoi(os.Getenv(key)); err == nil {
		return v
	}
	return def
}

func envFloat(key string, def float64) float64 {
	if v, err := strconv.ParseFloat(os.Getenv(key), 64); err == nil {
		return v
	}
	return def
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: ppc <command>")
	fmt.Fprintln(os.Stderr, "commands: foxy, foxy-probe, ws, register, gen-provider, webui, mock-upstream [port], sanitize [root], version")
}
