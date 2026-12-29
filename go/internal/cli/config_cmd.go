package cli

import (
	"fmt"
	"os"
	"sort"

	"github.com/spf13/cobra"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/config"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

func newConfigCmd(rt *AppRuntime) *cobra.Command {
	cfgCmd := &cobra.Command{
		Use:   "config",
		Short: "Manage CLI profiles and local configuration (~/.config/fuckuestc/config.toml).",
	}

	profileCmd := &cobra.Command{
		Use:   "profile",
		Short: "List, select, add, or remove named service profiles.",
	}

	profileListCmd := &cobra.Command{
		Use:   "list",
		Short: "List configured profiles and indicate the active profile.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			cfg, err := config.LoadConfig(ctx.ConfigDir)
			if err != nil {
				return err
			}
			var others []string
			for k := range cfg.Profiles {
				if k != config.DefaultProfileName {
					others = append(others, k)
				}
			}
			sort.Strings(others)
			ordered := append([]string{config.DefaultProfileName}, others...)
			rows := make([]map[string]any, 0, len(ordered))
			for _, name := range ordered {
				prof := cfg.Profiles[name]
				rows = append(rows, map[string]any{
					"name":                 name,
					"current":              name == cfg.CurrentProfile,
					"active_in_invocation": name == ctx.ProfileName,
					"account_url":          prof.AccountURL,
					"wiki_url":             prof.WikiURL,
					"bbs_url":              prof.BBSURL,
				})
			}
			ctx.Emit(
				map[string]any{"current_profile": cfg.CurrentProfile, "items": rows},
				output.EmitOptions{
					Columns: []output.Column{
						{Key: "name", Label: "Profile"},
						{Key: "current", Label: "Default"},
						{Key: "account_url", Label: "Account URL"},
						{Key: "wiki_url", Label: "Wiki URL"},
						{Key: "bbs_url", Label: "BBS URL"},
					},
					Title:      "Profiles",
					PlainField: "name",
				},
			)
			return nil
		},
	}

	profileUseCmd := &cobra.Command{
		Use:   "use <name>",
		Short: "Switch the default profile in config.toml.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			target, err := config.ValidateProfileName(args[0])
			if err != nil {
				return err
			}
			cfg, err := config.LoadConfig(ctx.ConfigDir)
			if err != nil {
				return err
			}
			prof, ok := cfg.Profiles[target]
			if !ok {
				return clierr.WithHint(
					fmt.Sprintf("Profile '%s' does not exist.", target),
					clierr.NotFound,
					fmt.Sprintf("Create it first with: fu config profile add %s --account-url ...", target),
				)
			}
			cfg.CurrentProfile = target
			path, err := config.SaveConfig(cfg, ctx.ConfigDir)
			if err != nil {
				return err
			}
			ctx.Emit(
				map[string]any{
					"ok":              true,
					"current_profile": target,
					"profile":         prof.ToMap(),
					"config_path":     path,
				},
				output.EmitOptions{Title: "Active Profile Updated", PlainField: "current_profile"},
			)
			return nil
		},
	}

	var addAccountURL, addWikiURL, addBBSURL string
	var addUse bool
	profileAddCmd := &cobra.Command{
		Use:   "add <name>",
		Short: "Add or update a named environment profile.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			target, err := config.ValidateProfileName(args[0])
			if err != nil {
				return err
			}
			accURL, err := config.NormalizeBaseURL(addAccountURL, "--account-url")
			if err != nil {
				return err
			}
			wikiURL, err := config.NormalizeBaseURL(addWikiURL, "--wiki-url")
			if err != nil {
				return err
			}
			bbsURL, err := config.NormalizeBaseURL(addBBSURL, "--bbs-url")
			if err != nil {
				return err
			}
			prof := config.ProfileConfig{AccountURL: accURL, WikiURL: wikiURL, BBSURL: bbsURL}
			cfg, err := config.LoadConfig(ctx.ConfigDir)
			if err != nil {
				return err
			}
			cfg.Profiles[target] = prof
			if addUse {
				cfg.CurrentProfile = target
			}
			path, err := config.SaveConfig(cfg, ctx.ConfigDir)
			if err != nil {
				return err
			}
			ctx.Emit(
				map[string]any{
					"ok":              true,
					"name":            target,
					"current_profile": cfg.CurrentProfile,
					"profile":         prof.ToMap(),
					"config_path":     path,
				},
				output.EmitOptions{Title: fmt.Sprintf("Profile '%s' Saved", target), PlainField: "name"},
			)
			return nil
		},
	}
	profileAddCmd.Flags().StringVar(&addAccountURL, "account-url", config.DefaultAccountURL, "Base URL for account service.")
	profileAddCmd.Flags().StringVar(&addWikiURL, "wiki-url", config.DefaultWikiURL, "Base URL for wiki service.")
	profileAddCmd.Flags().StringVar(&addBBSURL, "bbs-url", config.DefaultBBSURL, "Base URL for bbs archive service.")
	profileAddCmd.Flags().BoolVar(&addUse, "use", false, "Also switch current_profile to this profile.")

	profileRmCmd := &cobra.Command{
		Use:   "rm <name>",
		Short: "Remove a named profile from config.toml.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			target, err := config.ValidateProfileName(args[0])
			if err != nil {
				return err
			}
			if target == config.DefaultProfileName {
				return clierr.New(
					fmt.Sprintf("Cannot remove built-in default profile '%s'.", config.DefaultProfileName),
					clierr.Usage,
				)
			}
			cfg, err := config.LoadConfig(ctx.ConfigDir)
			if err != nil {
				return err
			}
			if _, ok := cfg.Profiles[target]; !ok {
				return clierr.New(fmt.Sprintf("Profile '%s' does not exist.", target), clierr.NotFound)
			}
			delete(cfg.Profiles, target)
			if cfg.CurrentProfile == target {
				cfg.CurrentProfile = config.DefaultProfileName
			}
			path, err := config.SaveConfig(cfg, ctx.ConfigDir)
			if err != nil {
				return err
			}
			ctx.Emit(
				map[string]any{
					"ok":              true,
					"removed":         target,
					"current_profile": cfg.CurrentProfile,
					"config_path":     path,
				},
				output.EmitOptions{Title: "Profile Removed", PlainField: "removed"},
			)
			return nil
		},
	}

	profileCmd.AddCommand(profileListCmd, profileUseCmd, profileAddCmd, profileRmCmd)

	showCmd := &cobra.Command{
		Use:   "show",
		Short: "Display effective resolved configuration and configured profiles.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			cfg, err := config.LoadConfig(ctx.ConfigDir)
			if err != nil {
				return err
			}
			cfgPath := config.GetConfigPath(ctx.ConfigDir)
			_, statErr := os.Stat(cfgPath)
			profs := make(map[string]any, len(cfg.Profiles))
			for k, v := range cfg.Profiles {
				profs[k] = v.ToMap()
			}
			ctx.Emit(
				map[string]any{
					"config_path":       cfgPath,
					"exists":            statErr == nil,
					"current_profile":   cfg.CurrentProfile,
					"effective_profile": ctx.ProfileName,
					"account_url":       ctx.Profile.AccountURL,
					"wiki_url":          ctx.Profile.WikiURL,
					"bbs_url":           ctx.Profile.BBSURL,
					"default_format":    cfg.DefaultFormat,
					"effective_format":  ctx.EffectiveFormat,
					"timeout":           ctx.Timeout,
					"retries":           ctx.Retries,
					"auto_update_check": cfg.AutoUpdateCheck,
					"profiles":          profs,
				},
				output.EmitOptions{Title: "Effective Configuration"},
			)
			return nil
		},
	}

	setCmd := &cobra.Command{
		Use:   "set <key> <value>",
		Short: "Persist a configuration setting in config.toml.",
		Args:  cobra.ExactArgs(2),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			cfg, err := config.LoadConfig(ctx.ConfigDir)
			if err != nil {
				return err
			}
			updated, err := config.ApplyConfigSetting(cfg, args[0], args[1], ctx.ProfileName)
			if err != nil {
				return err
			}
			path, err := config.SaveConfig(cfg, ctx.ConfigDir)
			if err != nil {
				return err
			}
			payload := map[string]any{
				"ok":          true,
				"config_path": path,
			}
			for k, v := range updated {
				payload[k] = v
			}
			ctx.Emit(payload, output.EmitOptions{Title: "Configuration Updated"})
			return nil
		},
	}

	cfgCmd.AddCommand(profileCmd, showCmd, setCmd)
	return cfgCmd
}
