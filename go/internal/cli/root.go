package cli

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/spf13/cobra"
	"github.com/spf13/pflag"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/config"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/updater"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/version"
)

var (
	hoistableBoolFlags = map[string]bool{
		"--json":     true,
		"--verbose":  true,
		"--quiet":    true,
		"--dry-run":  true,
		"--no-proxy": true,
		"--yes":      true,
		"-y":         true,
	}
	hoistableValueFlags = map[string]bool{
		"--profile":     true,
		"-p":            true,
		"--token":       true,
		"--timeout":     true,
		"--retries":     true,
		"--account-url": true,
		"--wiki-url":    true,
		"--bbs-url":     true,
		"-f":            true,
		"--format":      true,
	}
)

type GlobalFlags struct {
	Profile     string
	Token       string
	AccountURL  string
	WikiURL     string
	BBSURL      string
	Format      string
	JSONOutput  bool
	Timeout     float64
	TimeoutSet  bool
	Retries     int
	RetriesSet  bool
	NoProxy     bool
	Yes         bool
	DryRun      bool
	Verbose     bool
	Quiet       bool
	ShowVersion bool
}

type CliContext struct {
	ProfileName     string
	Format          string
	IsJSON          bool
	Yes             bool
	DryRun          bool
	Quiet           bool
	Verbose         bool
	Timeout         float64
	Retries         int
	NoProxy         bool
	CLIToken        string
	ConfigDir       string
	AppConfig       *config.AppConfig
	Profile         config.ProfileConfig
	EffectiveFormat string
	Transport       http.RoundTripper
	SleepFn         func(time.Duration)
	Out             io.Writer
	ErrOut          io.Writer
	In              io.Reader
	StdoutTTY       *bool
	StdinTTY        *bool
	ForceAutoUpdate bool

	clientMu sync.Mutex
	client   *httpclient.RestClient
}

func (c *CliContext) Client() *httpclient.RestClient {
	c.clientMu.Lock()
	defer c.clientMu.Unlock()
	if c.client == nil {
		cl := httpclient.New(
			c.ProfileName,
			c.Profile,
			c.Timeout,
			c.Retries,
			c.Verbose,
			c.CLIToken,
			c.NoProxy,
			c.ConfigDir,
		)
		cl.Transport = c.Transport
		cl.SleepFn = c.SleepFn
		c.client = cl
	}
	return c.client
}

func (c *CliContext) Close() {
	c.clientMu.Lock()
	cl := c.client
	c.client = nil
	c.clientMu.Unlock()
	if cl != nil {
		cl.Close()
	}
}

func (c *CliContext) Request(service, method, path string, opts httpclient.RequestOptions) (*httpclient.Response, error) {
	return c.Client().Request(service, method, path, opts)
}

func (c *CliContext) RequestJSON(service, method, path string, opts httpclient.RequestOptions) (any, error) {
	return c.Client().RequestJSON(service, method, path, opts)
}

func (c *CliContext) Emit(data any, opts output.EmitOptions) {
	if opts.EffectiveFormat == "" {
		opts.EffectiveFormat = c.EffectiveFormat
	}
	opts.Quiet = c.Quiet
	if opts.Out == nil {
		opts.Out = c.outWriter()
	}
	output.Emit(data, opts)
}

func (c *CliContext) EmitCollection(payload any, rows []map[string]any, opts output.EmitOptions) {
	eff := c.EffectiveFormat
	if eff == "json" || (c.IsJSON && eff != "jsonl") {
		c.Emit(payload, opts)
		return
	}
	if eff == "markdown" && opts.HasMarkdown {
		c.Emit(payload, opts)
		return
	}
	if eff == "plain" && opts.HasPlain && !c.Quiet {
		c.Emit(payload, opts)
		return
	}
	c.Emit(rows, opts)
}

func (c *CliContext) ConfirmOrAbort(prompt string) error {
	if c.Yes {
		return nil
	}
	isTTY := output.IsStdinTTY()
	if c.StdinTTY != nil {
		isTTY = *c.StdinTTY
	}
	if !isTTY {
		return clierr.WithHint(
			fmt.Sprintf("Confirmation required ('%s'), but stdin is not an interactive TTY.", prompt),
			clierr.Usage,
			"Pass --yes (-y) to confirm non-interactively.",
		)
	}
	fmt.Fprintf(c.errWriter(), "%s [y/N]: ", prompt)
	r := c.inReader()
	line, _ := bufio.NewReader(r).ReadString('\n')
	ans := strings.ToLower(strings.TrimSpace(line))
	if ans != "y" && ans != "yes" {
		return clierr.New("Aborted by user.", clierr.Usage)
	}
	return nil
}

func (c *CliContext) outWriter() io.Writer {
	if c.Out != nil {
		return c.Out
	}
	return os.Stdout
}

func (c *CliContext) errWriter() io.Writer {
	if c.ErrOut != nil {
		return c.ErrOut
	}
	return os.Stderr
}

func (c *CliContext) inReader() io.Reader {
	if c.In != nil {
		return c.In
	}
	return os.Stdin
}

type AppRuntime struct {
	RootCmd         *cobra.Command
	Flags           GlobalFlags
	Ctx             *CliContext
	SawYes          bool
	InvokedSub      string
	Out             io.Writer
	ErrOut          io.Writer
	In              io.Reader
	ConfigDir       string
	Transport       http.RoundTripper
	SleepFn         func(time.Duration)
	StdoutTTY       *bool
	StdinTTY        *bool
	ForceAutoUpdate bool
	OpenBrowser     func(string) error
}

func BuildCliContext(rt *AppRuntime) (*CliContext, error) {
	f := &rt.Flags
	fmtNorm := strings.ToLower(strings.TrimSpace(f.Format))
	if fmtNorm == "" {
		fmtNorm = "auto"
	}
	if !config.IsValidFormat(fmtNorm) {
		return nil, clierr.New(
			fmt.Sprintf("Unsupported --format '%s'. Choose from: %s.", f.Format, strings.Join(config.ValidFormats, ", ")),
			clierr.Usage,
		)
	}
	appCfg, err := config.LoadConfig(rt.ConfigDir)
	if err != nil {
		return nil, err
	}
	profName, profCfg, err := config.ResolveEffectiveProfile(
		appCfg, f.Profile, f.AccountURL, f.WikiURL, f.BBSURL,
	)
	if err != nil {
		return nil, err
	}
	effFmt, isJSON := output.ResolveOutputFormat(fmtNorm, f.JSONOutput, appCfg.DefaultFormat, rt.StdoutTTY)

	resolvedTimeout := appCfg.Timeout
	if f.TimeoutSet {
		resolvedTimeout = f.Timeout
	}
	if resolvedTimeout <= 0 {
		return nil, clierr.New("--timeout must be greater than 0.", clierr.Usage)
	}
	resolvedRetries := appCfg.Retries
	if f.RetriesSet {
		resolvedRetries = f.Retries
	}
	if resolvedRetries < 0 {
		return nil, clierr.New("--retries must be non-negative.", clierr.Usage)
	}

	storedFmt := fmtNorm
	if f.JSONOutput {
		storedFmt = "json"
	}
	return &CliContext{
		ProfileName:     profName,
		Format:          storedFmt,
		IsJSON:          isJSON,
		Yes:             f.Yes || rt.SawYes,
		DryRun:          f.DryRun,
		Quiet:           f.Quiet,
		Verbose:         f.Verbose,
		Timeout:         resolvedTimeout,
		Retries:         resolvedRetries,
		NoProxy:         f.NoProxy || config.IsNoProxyEnv(),
		CLIToken:        f.Token,
		ConfigDir:       rt.ConfigDir,
		AppConfig:       appCfg,
		Profile:         profCfg,
		EffectiveFormat: effFmt,
		Transport:       rt.Transport,
		SleepFn:         rt.SleepFn,
		Out:             rt.Out,
		ErrOut:          rt.ErrOut,
		In:              rt.In,
		StdoutTTY:       rt.StdoutTTY,
		StdinTTY:        rt.StdinTTY,
		ForceAutoUpdate: rt.ForceAutoUpdate,
	}, nil
}

func resolveLeafOptionNames(root *cobra.Command, args []string) (map[string]bool, map[string]bool, int) {
	cur := root
	idx := 0
	cmdStartIdx := -1
	for idx < len(args) {
		tok := args[idx]
		if tok == "--" {
			break
		}
		if strings.HasPrefix(tok, "-") {
			if hoistableValueFlags[tok] {
				idx += 2
			} else {
				idx++
			}
			continue
		}
		var found *cobra.Command
		for _, sub := range cur.Commands() {
			if sub.Name() == tok {
				found = sub
				break
			}
			for _, a := range sub.Aliases {
				if a == tok {
					found = sub
					break
				}
			}
			if found != nil {
				break
			}
		}
		if found != nil {
			if cmdStartIdx < 0 {
				cmdStartIdx = idx
			}
			cur = found
			idx++
		} else {
			break
		}
	}

	owned := map[string]bool{}
	valueOwned := map[string]bool{}
	if cur != root {
		cur.Flags().VisitAll(func(fl *pflag.Flag) {
			longName := "--" + fl.Name
			owned[longName] = true
			isBool := fl.Value.Type() == "bool"
			if !isBool {
				valueOwned[longName] = true
			}
			if fl.Shorthand != "" {
				shortName := "-" + fl.Shorthand
				owned[shortName] = true
				if !isBool {
					valueOwned[shortName] = true
				}
			}
		})
	}
	if cmdStartIdx < 0 {
		cmdStartIdx = len(args)
	}
	return owned, valueOwned, cmdStartIdx
}

// HoistGlobalOptions mirrors Python main.py:_hoist_global_options verbatim.
func HoistGlobalOptions(root *cobra.Command, args []string) ([]string, bool) {
	leafOpts, leafValueOpts, cmdStartIdx := resolveLeafOptionNames(root, args)
	prefix := append([]string(nil), args[:cmdStartIdx]...)
	var hoisted []string
	var remaining []string
	sawYes := false

	for pI := 0; pI < len(prefix); {
		pTok := prefix[pI]
		if pTok == "--yes" || pTok == "-y" {
			sawYes = true
		}
		if hoistableValueFlags[pTok] && pI+1 < len(prefix) {
			pI += 2
			continue
		}
		pI++
	}

	for i := cmdStartIdx; i < len(args); {
		tok := args[i]
		if tok == "--" {
			remaining = append(remaining, args[i:]...)
			break
		}
		if leafValueOpts[tok] && i+1 < len(args) {
			remaining = append(remaining, tok, args[i+1])
			i += 2
			continue
		}
		if (tok == "--yes" || tok == "-y") && !leafOpts[tok] {
			sawYes = true
		}
		if hoistableBoolFlags[tok] && !leafOpts[tok] {
			hoisted = append(hoisted, tok)
			i++
			continue
		}
		if hoistableValueFlags[tok] && !leafOpts[tok] && i+1 < len(args) {
			hoisted = append(hoisted, tok, args[i+1])
			i += 2
			continue
		}
		matchedEq := false
		for vflag := range hoistableValueFlags {
			if strings.HasPrefix(vflag, "--") && strings.HasPrefix(tok, vflag+"=") && !leafOpts[vflag] {
				hoisted = append(hoisted, tok)
				matchedEq = true
				break
			}
		}
		if matchedEq {
			i++
			continue
		}
		remaining = append(remaining, tok)
		i++
	}

	out := make([]string, 0, len(prefix)+len(hoisted)+len(remaining))
	out = append(out, prefix...)
	out = append(out, hoisted...)
	out = append(out, remaining...)
	return out, sawYes
}

func NewApp() *AppRuntime {
	rt := &AppRuntime{
		Flags: GlobalFlags{
			Format: "auto",
		},
	}

	root := &cobra.Command{
		Use:              "fu",
		Short:            "Unified pure-REST CLI for account.fuckuestc.com, fuckuestc.com (wiki), and bbs.fuckuestc.com.",
		SilenceUsage:     true,
		SilenceErrors:    true,
		TraverseChildren: true,
		CompletionOptions: cobra.CompletionOptions{
			DisableDefaultCmd: true,
		},
		PersistentPreRunE: func(cmd *cobra.Command, _ []string) error {
			// Skip context initialization for built-in help, bare root, or --version
			if rt.Flags.ShowVersion || cmd == rt.RootCmd {
				if rt.Flags.ShowVersion {
					fmt.Fprintf(rt.outWriter(), "fu (fuckuestc-cli) %s\n", version.Version)
				}
				return nil
			}
			// Track top-level subcommand name
			cur := cmd
			for cur.Parent() != nil && cur.Parent().Parent() != nil {
				cur = cur.Parent()
			}
			if cur.Parent() != nil {
				rt.InvokedSub = cur.Name()
			}
			if rt.RootCmd.Flags().Changed("timeout") {
				rt.Flags.TimeoutSet = true
			}
			if rt.RootCmd.Flags().Changed("retries") {
				rt.Flags.RetriesSet = true
			}
			ctx, err := BuildCliContext(rt)
			if err != nil {
				return err
			}
			rt.Ctx = ctx
			return nil
		},
		RunE: func(cmd *cobra.Command, _ []string) error {
			if rt.Flags.ShowVersion {
				return nil
			}
			return cmd.Help()
		},
	}

	pf := root.Flags()
	pf.StringVarP(&rt.Flags.Profile, "profile", "p", "", "Target profile name (overrides FUCKUESTC_PROFILE).")
	pf.StringVar(&rt.Flags.Token, "token", "", "Bearer token override (overrides FUCKUESTC_TOKEN).")
	pf.StringVar(&rt.Flags.AccountURL, "account-url", "", "Override account base URL.")
	pf.StringVar(&rt.Flags.WikiURL, "wiki-url", "", "Override wiki base URL.")
	pf.StringVar(&rt.Flags.BBSURL, "bbs-url", "", "Override bbs base URL.")
	pf.StringVarP(&rt.Flags.Format, "format", "f", "auto", "Output format: auto | table | json | jsonl | markdown | plain.")
	pf.BoolVar(&rt.Flags.JSONOutput, "json", false, "Emit JSON output (equivalent to --format json).")
	pf.Float64Var(&rt.Flags.Timeout, "timeout", 20.0, "Per-request HTTP timeout in seconds.")
	pf.IntVar(&rt.Flags.Retries, "retries", 2, "Max retries for idempotent transient HTTP/network errors.")
	pf.BoolVar(&rt.Flags.NoProxy, "no-proxy", false, "Ignore HTTP(S)/SOCKS proxy environment variables (or set FUCKUESTC_NO_PROXY=1).")
	pf.BoolVarP(&rt.Flags.Yes, "yes", "y", false, "Skip interactive confirmation prompts.")
	pf.BoolVar(&rt.Flags.DryRun, "dry-run", false, "Preview mutating operations without sending write requests.")
	pf.BoolVarP(&rt.Flags.Verbose, "verbose", "v", false, "Log redacted HTTP request trace to stderr.")
	pf.BoolVarP(&rt.Flags.Quiet, "quiet", "q", false, "Minimal output mode.")
	pf.BoolVarP(&rt.Flags.ShowVersion, "version", "V", false, "Show CLI version and exit.")

	root.AddCommand(
		newCompletionCmd(rt),
		newConfigCmd(rt),
		newAuthCmd(rt),
		newAdminCmd(rt),
		newRawAPICmd(rt),
		newUpgradeCmd(rt),
		newBBSCmd(rt),
		newWikiCmd(rt),
	)

	rt.RootCmd = root
	return rt
}

func (rt *AppRuntime) outWriter() io.Writer {
	if rt.Out != nil {
		return rt.Out
	}
	return os.Stdout
}

func (rt *AppRuntime) errWriter() io.Writer {
	if rt.ErrOut != nil {
		return rt.ErrOut
	}
	return os.Stderr
}

func (rt *AppRuntime) RunArgs(args []string) int {
	if rt.Out != nil {
		rt.RootCmd.SetOut(rt.Out)
	}
	if rt.ErrOut != nil {
		rt.RootCmd.SetErr(rt.ErrOut)
	}
	if rt.In != nil {
		rt.RootCmd.SetIn(rt.In)
	}

	reordered, sawYes := HoistGlobalOptions(rt.RootCmd, args)
	rt.SawYes = sawYes
	rt.RootCmd.SetArgs(reordered)

	defer func() {
		if rt.Ctx != nil {
			rt.Ctx.Close()
		}
	}()

	err := rt.RootCmd.Execute()
	if err != nil {
		var se *silentExitError
		if errors.As(err, &se) {
			return int(se.code)
		}
		var ce *clierr.CliError
		if errors.As(err, &ce) {
			isJSON := !output.IsStdoutTTY()
			if rt.StdoutTTY != nil {
				isJSON = !*rt.StdoutTTY
			}
			if rt.Ctx != nil {
				isJSON = rt.Ctx.IsJSON
			}
			output.EmitErrorTo(rt.errWriter(), ce, isJSON)
			return int(ce.ExitCode)
		}
		// Cobra / pflag argument parsing error -> ExitCode.Usage (2)
		isJSON := !output.IsStdoutTTY()
		if rt.StdoutTTY != nil {
			isJSON = !*rt.StdoutTTY
		}
		if rt.Ctx != nil {
			isJSON = rt.Ctx.IsJSON
		}
		output.EmitErrorTo(rt.errWriter(), clierr.New(err.Error(), clierr.Usage), isJSON)
		return int(clierr.Usage)
	}

	if rt.Ctx != nil && rt.InvokedSub != "" && !rt.Flags.ShowVersion {
		updater.MaybeNotifyUpdate(
			rt.Ctx.Client(),
			rt.Ctx.Profile.WikiURL,
			rt.Ctx.ConfigDir,
			rt.Ctx.AppConfig.AutoUpdateCheck,
			rt.Ctx.Quiet,
			rt.Ctx.IsJSON,
			rt.Ctx.EffectiveFormat,
			rt.InvokedSub,
			rt.Ctx.ForceAutoUpdate,
		)
	}
	return int(clierr.OK)
}

func Execute(args []string) int {
	rt := NewApp()
	return rt.RunArgs(args)
}

func newCompletionCmd(rt *AppRuntime) *cobra.Command {
	return &cobra.Command{
		Use:   "completion <bash|zsh|fish>",
		Short: "Generate shell completion script for bash, zsh, or fish.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			shell := strings.ToLower(strings.TrimSpace(args[0]))
			prog := "fu"
			if len(os.Args) > 0 && strings.HasSuffix(filepath.Base(os.Args[0]), "fuckuestc") {
				prog = "fuckuestc"
			}
			rt.RootCmd.Use = prog
			out := rt.outWriter()
			switch shell {
			case "bash":
				return rt.RootCmd.GenBashCompletionV2(out, true)
			case "zsh":
				return rt.RootCmd.GenZshCompletion(out)
			case "fish":
				return rt.RootCmd.GenFishCompletion(out, true)
			default:
				return clierr.New(
					fmt.Sprintf("Unsupported shell '%s'. Expected one of: bash, zsh, fish.", args[0]),
					clierr.Usage,
				)
			}
		},
	}
}
