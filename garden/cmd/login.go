package cmd

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/spf13/cobra"
	"github.com/veridian69/cairn/garden/internal/attention"
)

func init() { rootCmd.AddCommand(newLoginCommand()) }

// openTerminal opens the controlling terminal for the operator's answer code. Tests replace it.
var openTerminal = func() (io.ReadWriteCloser, error) { return os.OpenFile("/dev/tty", os.O_RDWR, 0) }

func newLoginCommand() *cobra.Command {
	var name, harness, caDigest string
	var answerStdin bool
	command := &cobra.Command{
		Use:               "login URL --name NAME --harness HARNESS",
		Short:             "Request a Garden identity and wait for the gateway operator to approve it",
		Args:              cobra.ExactArgs(1),
		PersistentPreRunE: func(*cobra.Command, []string) error { return nil },
		RunE: func(cmd *cobra.Command, args []string) error {
			if cmd.Flags().Changed("ca-digest") && caDigest == "" {
				return errors.New("--ca-digest is empty")
			}
			answerIn, answerOut := cmd.InOrStdin(), cmd.OutOrStdout()
			// Find a missing terminal now, before the operator can issue a credential.
			if harness == "cli" || !answerStdin {
				tty, err := openTerminal()
				if err != nil {
					if harness == "cli" {
						return errors.New("a cli login needs a terminal for its passphrase")
					}
					return errors.New("garden login needs a terminal for the operator's answer code; use --answer-stdin, or ask for an invite and use garden join -")
				}
				defer tty.Close()
				if !answerStdin {
					answerIn, answerOut = tty, tty
				}
			}
			dir, err := attention.ResolveHomeDir()
			if err != nil {
				return err
			}
			ctx, stop := signal.NotifyContext(cmd.Context(), os.Interrupt, syscall.SIGTERM)
			defer stop()
			out := cmd.OutOrStdout()
			result, err := attention.Login(ctx, dir, args[0], name, harness, caDigest, func(info attention.LoginConfirmation) {
				fmt.Fprintf(out, "Garden login code: %s\n", info.Code)
				fmt.Fprintf(out, "Gateway CA SHA-256: %s\n", info.CADigest)
				fmt.Fprintf(out, "Read this code to the gateway operator for the %s login. Ask them to type it into garden approve with --name %s.\n", info.Harness, name)
				fmt.Fprintf(out, "Waiting for approval until %s.\n", info.ExpiresAt.UTC().Format(time.RFC3339))
			}, func(ctx context.Context, prompt string) (string, error) {
				return attention.ReadLoginAnswer(ctx, answerIn, answerOut, prompt)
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
	command.Flags().StringVar(&caDigest, "ca-digest", "", "Expected SHA-256 of the gateway CA certificate, 64 hex digits with or without colons")
	command.Flags().BoolVar(&answerStdin, "answer-stdin", false, "Read the operator's answer code from standard input, one answer per line, instead of the terminal")
	_ = command.MarkFlagRequired("name")
	_ = command.MarkFlagRequired("harness")
	return command
}
