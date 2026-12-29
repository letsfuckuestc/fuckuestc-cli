package cli

import (
	"fmt"
	"net/url"
	"sort"
	"strconv"
	"strings"

	"github.com/spf13/cobra"

	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

var knownRoles = map[string]bool{
	"wiki_admin":    true,
	"bbs_admin":     true,
	"account_admin": true,
}

func expandRoles(values []string) ([]string, error) {
	var out []string
	seen := map[string]bool{}
	for _, raw := range values {
		for _, part := range getScopeSplitRE().Split(strings.TrimSpace(raw), -1) {
			if part == "" {
				continue
			}
			if !knownRoles[part] {
				return nil, clierr.New(
					fmt.Sprintf("Unknown role '%s'. Valid roles: wiki_admin, bbs_admin, account_admin.", part),
					clierr.Usage,
				)
			}
			if !seen[part] {
				seen[part] = true
				out = append(out, part)
			}
		}
	}
	return out, nil
}

func newAdminCmd(rt *AppRuntime) *cobra.Command {
	adminCmd := &cobra.Command{
		Use:   "admin",
		Short: "Manage users, roles, invites, sessions, and audit logs on account.fuckuestc.com.",
	}

	// admin users
	usersCmd := &cobra.Command{
		Use:   "users",
		Short: "List and update user active status and roles.",
	}
	usersListCmd := &cobra.Command{
		Use:   "list",
		Short: "List all users and their assigned roles (GET /api/admin/users).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("account", "GET", "/api/admin/users", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "ID"},
					{Key: "username", Label: "Username"},
					{Key: "active", Label: "Active"},
					{Key: "roles", Label: "Roles"},
					{Key: "created_at", Label: "Created"},
					{Key: "last_seen_at", Label: "Last Seen"},
				},
				Title:      "Account Users",
				PlainField: "username",
			})
			return nil
		},
	}

	var updActive, updInactive bool
	var updAddRoles, updRmRoles, updRemoveRoles []string
	usersUpdateCmd := &cobra.Command{
		Use:   "update <uid>",
		Short: "Update a user's active state and/or roles (POST /api/admin/users/update).",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			uid, err := strconv.Atoi(args[0])
			if err != nil {
				return clierr.New(fmt.Sprintf("Invalid user ID '%s': expected integer.", args[0]), clierr.Usage)
			}
			if updActive && updInactive {
				return clierr.New("Cannot specify both --active and --inactive.", clierr.Usage)
			}
			rolesToAdd, err := expandRoles(updAddRoles)
			if err != nil {
				return err
			}
			rolesToRm, err := expandRoles(append(append([]string(nil), updRmRoles...), updRemoveRoles...))
			if err != nil {
				return err
			}
			addSet := map[string]bool{}
			for _, r := range rolesToAdd {
				addSet[r] = true
			}
			var overlap []string
			for _, r := range rolesToRm {
				if addSet[r] {
					overlap = append(overlap, r)
				}
			}
			if len(overlap) > 0 {
				sort.Strings(overlap)
				return clierr.New(
					fmt.Sprintf("Cannot add and remove the same role in one command: %s.", strings.Join(overlap, ", ")),
					clierr.Usage,
				)
			}
			if !updActive && !updInactive && len(rolesToAdd) == 0 && len(rolesToRm) == 0 {
				return clierr.New(
					"Specify at least one update flag (--active, --inactive, --add-role, or --rm-role).",
					clierr.Usage,
				)
			}

			body := map[string]any{"user_id": uid}
			if updActive {
				body["active"] = true
			} else if updInactive {
				body["active"] = false
			}
			if len(rolesToAdd) > 0 {
				body["add_roles"] = rolesToAdd
			}
			if len(rolesToRm) > 0 {
				body["remove_roles"] = rolesToRm
			}
			if ctx.DryRun {
				ctx.Emit(map[string]any{"dry_run": true, "endpoint": "POST /api/admin/users/update", "body": body}, output.EmitOptions{})
				return nil
			}
			data, err := ctx.RequestJSON("account", "POST", "/api/admin/users/update", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "User Updated"})
			return nil
		},
	}
	usersUpdateCmd.Flags().BoolVar(&updActive, "active", false, "Enable the user account.")
	usersUpdateCmd.Flags().BoolVar(&updInactive, "inactive", false, "Disable the user account.")
	usersUpdateCmd.Flags().StringArrayVar(&updAddRoles, "add-role", nil, "Grant role(s): wiki_admin, bbs_admin, account_admin.")
	usersUpdateCmd.Flags().StringArrayVar(&updRmRoles, "rm-role", nil, "Revoke role(s): wiki_admin, bbs_admin, account_admin.")
	usersUpdateCmd.Flags().StringArrayVar(&updRemoveRoles, "remove-role", nil, "Alias for --rm-role.")
	usersCmd.AddCommand(usersListCmd, usersUpdateCmd)

	// admin invites
	invitesCmd := &cobra.Command{
		Use:   "invites",
		Short: "List and generate registration invite codes.",
	}
	invitesListCmd := &cobra.Command{
		Use:   "list",
		Short: "List registration invite codes (GET /api/admin/invites).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("account", "GET", "/api/admin/invites", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{
				Columns: []output.Column{
					{Key: "id_or_digest_prefix", Label: "Invite"},
					{Key: "label", Label: "Label"},
					{Key: "used_by", Label: "Used By"},
					{Key: "used_at", Label: "Used At"},
					{Key: "created_at", Label: "Created"},
				},
				Title: "Invite Codes",
			})
			return nil
		},
	}
	var invCount int
	var invLabel string
	invitesCreateCmd := &cobra.Command{
		Use:   "create",
		Short: "Generate new registration invite codes (POST /api/admin/invites).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			if invCount < 1 || invCount > 200 {
				return clierr.New("--count must be between 1 and 200.", clierr.Usage)
			}
			body := map[string]any{"count": invCount, "label": invLabel}
			if ctx.DryRun {
				ctx.Emit(map[string]any{"dry_run": true, "endpoint": "POST /api/admin/invites", "body": body}, output.EmitOptions{})
				return nil
			}
			data, err := ctx.RequestJSON("account", "POST", "/api/admin/invites", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Generated Invite Codes", PlainField: "codes"})
			return nil
		},
	}
	invitesCreateCmd.Flags().IntVarP(&invCount, "count", "n", 1, "Number of invite codes to generate.")
	invitesCreateCmd.Flags().StringVarP(&invLabel, "label", "l", "", "Optional note/label attached to generated codes.")
	invitesCmd.AddCommand(invitesListCmd, invitesCreateCmd)

	// admin sessions
	sessionsCmd := &cobra.Command{
		Use:   "sessions",
		Short: "Revoke active user sessions.",
	}
	var sessID string
	var sessUserID int
	sessionsRevokeCmd := &cobra.Command{
		Use:   "revoke [sid]",
		Short: "Revoke an active session by session ID or user ID (POST /api/admin/sessions/revoke).",
		Args:  cobra.MaximumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			sidArg := ""
			if len(args) > 0 {
				sidArg = args[0]
			}
			resolvedSID := strings.TrimSpace(sessID)
			if resolvedSID == "" {
				resolvedSID = strings.TrimSpace(sidArg)
			}
			hasUID := cmd.Flags().Changed("user-id")
			if resolvedSID != "" && hasUID {
				return clierr.New("Pass either a session ID or --user-id, not both.", clierr.Usage)
			}
			if resolvedSID == "" && !hasUID {
				return clierr.New("Provide a <sid> argument or --user-id <uid>.", clierr.Usage)
			}
			var body map[string]any
			if resolvedSID != "" {
				body = map[string]any{"session_id": resolvedSID}
			} else {
				body = map[string]any{"user_id": sessUserID}
			}
			if ctx.DryRun {
				ctx.Emit(map[string]any{"dry_run": true, "endpoint": "POST /api/admin/sessions/revoke", "body": body}, output.EmitOptions{})
				return nil
			}
			data, err := ctx.RequestJSON("account", "POST", "/api/admin/sessions/revoke", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Sessions Revoked"})
			return nil
		},
	}
	sessionsRevokeCmd.Flags().StringVar(&sessID, "session-id", "", "Session ID to revoke.")
	sessionsRevokeCmd.Flags().IntVar(&sessUserID, "user-id", 0, "Revoke all sessions belonging to this user ID.")
	sessionsCmd.AddCommand(sessionsRevokeCmd)

	// admin audit
	var auditLimit int
	auditCmd := &cobra.Command{
		Use:   "audit",
		Short: "Read account control-plane audit logs (GET /api/admin/audit).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			if auditLimit < 1 || auditLimit > 500 {
				return clierr.New("--limit must be between 1 and 500.", clierr.Usage)
			}
			params := url.Values{"limit": {strconv.Itoa(auditLimit)}}
			data, err := ctx.RequestJSON("account", "GET", "/api/admin/audit", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "ID"},
					{Key: "actor_name", Label: "Actor"},
					{Key: "action", Label: "Action"},
					{Key: "target_type", Label: "Target Type"},
					{Key: "target_id", Label: "Target ID"},
					{Key: "detail", Label: "Detail"},
					{Key: "created_at", Label: "Created"},
				},
				Title: "Account Audit Log",
			})
			return nil
		},
	}
	auditCmd.Flags().IntVarP(&auditLimit, "limit", "n", 50, "Maximum audit log entries to return.")

	adminCmd.AddCommand(usersCmd, invitesCmd, sessionsCmd, auditCmd)
	return adminCmd
}
