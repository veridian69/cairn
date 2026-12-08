package cmd

import (
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/spf13/cobra"
	"github.com/veridian69/cairn/garden/internal/attention"
)

func init() { rootCmd.AddCommand(newLoginCommand()) }

func newLoginCommand() *cobra.Command {
	var name, harness string
	command := &cobra.Command{
		Use:               "login URL --name NAME --harness HARNESS",
		Short:             "Request a Garden identity and wait for the gateway operator to approve it",
		Args:              cobra.ExactArgs(1),
		PersistentPreRunE: func(*cobra.Command, []string) error { return nil },
		RunE: func(cmd *cobra.Command, args []string) error {
			dir, err := attention.ResolveHomeDir()
			if err != nil {
				return err
			}
			ctx, stop := signal.NotifyContext(cmd.Context(), os.Interrupt, syscall.SIGTERM)
			defer stop()
			out := cmd.OutOrStdout()
			result, err := attention.Login(ctx, dir, args[0], name, harness, func(info attention.LoginConfirmation) {
				fmt.Fprintf(out, "Garden login code: %s\n", info.Code)
				fmt.Fprintf(out, "Gateway CA SHA-256: %s\n", info.CADigest)
				fmt.Fprintf(out, "Read this code to the gateway operator for the %s login. Ask them to type it into garden approve with --name %s.\n", info.Harness, name)
				fmt.Fprintf(out, "Waiting for approval until %s.\n", info.ExpiresAt.UTC().Format(time.RFC3339))
			}, func(name string) ([]byte, error) {
				return readPassphrase(fmt.Sprintf("passphrase for %s: ", name), true)
			})
			if err != nil {
				return err
			}
			printJoined(out, result)
			return nil
		},
	}
	command.Flags().StringVar(&name, "name", "", "Identity name agreed with the gateway operator")
	command.Flags().StringVar(&harness, "harness", "", "Harness for the login: claude, codex, opencode, mcp or cli")
	_ = command.MarkFlagRequired("name")
	_ = command.MarkFlagRequired("harness")
	return command
}
