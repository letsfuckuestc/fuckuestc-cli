package main

import (
	"fmt"
	"os"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/cli"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/version"
)

func main() {
	// Zero-overhead fast path for `fu --version` / `fu -V`
	if len(os.Args) == 2 && (os.Args[1] == "--version" || os.Args[1] == "-V") {
		fmt.Printf("fu (fuckuestc-cli) %s\n", version.Version)
		return
	}
	os.Exit(cli.Execute(os.Args[1:]))
}
