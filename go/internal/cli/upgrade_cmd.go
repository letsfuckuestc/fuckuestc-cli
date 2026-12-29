package cli

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/spf13/cobra"

	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/updater"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/version"
)

func newUpgradeCmd(rt *AppRuntime) *cobra.Command {
	var checkOnly bool
	var force bool

	cmd := &cobra.Command{
		Use:   "upgrade",
		Short: "Check for updates or self-upgrade `fu` (`fuckuestc-cli`) with strict SHA-256 verification.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			manifest, err := updater.FetchAndCacheManifest(ctx.Client(), ctx.Profile.WikiURL, ctx.ConfigDir, ctx.Timeout)
			if err != nil {
				return err
			}

			updateAvailable := updater.CompareVersions(manifest.LatestVersion, version.Version) > 0
			if checkOnly {
				var shaVal any
				if manifest.SHA256 != "" {
					shaVal = manifest.SHA256
				}
				payload := map[string]any{
					"current_version":    version.Version,
					"latest_version":     manifest.LatestVersion,
					"update_available":   updateAvailable,
					"wheel_url":          manifest.WheelURL,
					"install_script_url": manifest.InstallScriptURL,
					"sha256":             shaVal,
				}
				if manifest.BinaryURL != "" {
					payload["binary_url"] = manifest.BinaryURL
					payload["binary_sha256"] = manifest.BinarySHA256
				}
				ctx.Emit(payload, output.EmitOptions{Title: "CLI Update Check"})
				return nil
			}

			if !updateAvailable && !force {
				ctx.Emit(
					map[string]any{
						"ok":              true,
						"updated":         false,
						"current_version": version.Version,
						"latest_version":  manifest.LatestVersion,
						"message":         "当前已是最新版本",
					},
					output.EmitOptions{Title: "CLI Up To Date"},
				)
				return nil
			}

			// Prefer native Go binary when manifest advertises one for current GOOS-GOARCH;
			// otherwise verify and install the signed wheel via uv.
			useNativeBinary := manifest.BinaryURL != ""
			targetURL := manifest.WheelURL
			targetRawSHA := manifest.SHA256
			defaultExt := ".whl"
			if useNativeBinary {
				targetURL = manifest.BinaryURL
				targetRawSHA = manifest.BinarySHA256
				defaultExt = ""
			}

			expectedSHA, err := updater.ValidateSHA256Hex(targetRawSHA)
			if err != nil {
				return err
			}
			filename, err := updater.SafeArtifactFilename(targetURL, manifest.LatestVersion, defaultExt)
			if err != nil {
				return err
			}

			if ctx.DryRun {
				ctx.Emit(
					map[string]any{
						"dry_run":         true,
						"current_version": version.Version,
						"target_version":  manifest.LatestVersion,
						"wheel_url":       manifest.WheelURL,
						"download_url":    targetURL,
						"sha256":          expectedSHA,
					},
					output.EmitOptions{Title: "CLI Upgrade Plan"},
				)
				return nil
			}

			if useNativeBinary {
				exePath, err := os.Executable()
				if err != nil {
					return clierr.New(fmt.Sprintf("Unable to determine current executable path: %v", err), clierr.Error)
				}
				exeDir := filepath.Dir(exePath)
				tmpDir, err := os.MkdirTemp(exeDir, ".fu-upgrade-*")
				if err != nil {
					return clierr.New(fmt.Sprintf("Failed to create temp upgrade directory: %v", err), clierr.Error)
				}
				defer func() { _ = os.RemoveAll(tmpDir) }()

				verifiedBin, err := updater.DownloadAndVerifyFile(ctx.Client(), targetURL, expectedSHA, tmpDir, filename, ctx.Timeout)
				if err != nil {
					return err
				}
				if err := os.Chmod(verifiedBin, 0o755); err != nil {
					return clierr.New(fmt.Sprintf("Failed to mark upgraded binary executable: %v", err), clierr.Error)
				}
				if err := os.Rename(verifiedBin, exePath); err != nil {
					return clierr.New(fmt.Sprintf("Failed to atomically replace binary '%s': %v", exePath, err), clierr.Error)
				}
			} else {
				uvBin := updater.FindUVBinary()
				if uvBin == "" {
					return clierr.WithHint(
						"Could not find 'uv' executable required for self-upgrade.",
						clierr.Error,
						fmt.Sprintf("Run `curl -fsSL %s | sh` to install uv and upgrade fu.", manifest.InstallScriptURL),
					)
				}
				tmpDir, err := os.MkdirTemp("", "fuckuestc-upgrade-*")
				if err != nil {
					return clierr.New(fmt.Sprintf("Failed to create temp upgrade directory: %v", err), clierr.Error)
				}
				defer func() { _ = os.RemoveAll(tmpDir) }()

				verifiedWheel, err := updater.DownloadAndVerifyFile(ctx.Client(), targetURL, expectedSHA, tmpDir, filename, ctx.Timeout)
				if err != nil {
					return err
				}
				subCmd := exec.Command(uvBin, "tool", "install", "--force", "--reinstall", "--refresh", verifiedWheel)
				subCmd.Env = updater.BuildUVSubprocessEnv(ctx.NoProxy)
				outBytes, runErr := subCmd.CombinedOutput()
				if runErr != nil {
					detail := strings.TrimSpace(string(outBytes))
					return clierr.WithHint(
						fmt.Sprintf("Self-upgrade via uv failed: %v %s", runErr, detail),
						clierr.Error,
						fmt.Sprintf("Retry manually with: curl -fsSL %s | sh", manifest.InstallScriptURL),
					)
				}
			}

			manifest.CheckedAt = float64(time.Now().UnixNano()) / 1e9
			_, _ = updater.SaveUpdateCache(manifest.ToCacheMap(), ctx.ConfigDir)

			ctx.Emit(
				map[string]any{
					"ok":               true,
					"updated":          true,
					"previous_version": version.Version,
					"version":          manifest.LatestVersion,
					"wheel_url":        manifest.WheelURL,
					"sha256":           expectedSHA,
				},
				output.EmitOptions{Title: "CLI Upgraded"},
			)
			return nil
		},
	}

	cmd.Flags().BoolVar(&checkOnly, "check", false, "Check whether a newer CLI version is available without installing.")
	cmd.Flags().BoolVar(&force, "force", false, "Reinstall the latest release even if already on the latest version.")
	return cmd
}
