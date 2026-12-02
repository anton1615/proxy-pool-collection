// Command ppc is the multi-call binary for the proxy pool collection.
package main

import (
	"fmt"
	"os"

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
	case "version":
		fmt.Println(version)
	default:
		usage()
		os.Exit(2)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: ppc <command>")
	fmt.Fprintln(os.Stderr, "commands: sanitize [root], version")
}
