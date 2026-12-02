// Command ppc is the multi-call binary for the proxy pool collection.
package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"syscall"

	"github.com/anton1615/proxy-pool-collection/internal/foxy"
	"github.com/anton1615/proxy-pool-collection/internal/sanitize"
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

func usage() {
	fmt.Fprintln(os.Stderr, "usage: ppc <command>")
	fmt.Fprintln(os.Stderr, "commands: foxy, sanitize [root], version")
}
