package cmd

import (
	"crypto/ecdh"
	"crypto/rand"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"time"

	"github.com/spf13/cobra"
	"github.com/veridian69/cairn/garden/internal/garden"
	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
)

func init() { rootCmd.AddCommand(newApproveCommand()) }

func newApproveCommand() *cobra.Command {
	var o inviteOptions
	var deny string
	command := &cobra.Command{
		Use:   "approve [CODE]",
		Short: "List, approve or deny pending Garden logins on the gateway host",
		Long: "Run on the gateway host as root. With no argument, list pending logins. " +
			"Type the code the requester reads out. Approve it with the agreed --name and --admin-token-file. " +
			"Use --deny CODE to remove a pending request.",
		Args:              cobra.MaximumNArgs(1),
		PersistentPreRunE: func(*cobra.Command, []string) error { return nil },
		RunE: func(cmd *cobra.Command, args []string) error {
			if cmd.Flags().Changed("deny") {
				if deny == "" || len(args) != 0 || o.name != "" || o.reissue || o.expires != "" {
					return errors.New("use garden approve --deny CODE to deny a request")
				}
				return runApprove(cmd, o, deny, true, time.Now)
			}
			if len(args) == 0 {
				if o.name != "" || o.reissue || o.expires != "" {
					return errors.New("provide a login code to approve")
				}
				return runApprove(cmd, o, "", false, time.Now)
			}
			if o.name == "" || o.adminTokenFile == "" {
				return errors.New("approval requires --name and --admin-token-file")
			}
			if args[0] == "" {
				return errors.New("provide a login code to approve")
			}
			return runApprove(cmd, o, args[0], false, time.Now)
		},
	}
	addIssuanceFlags(command, &o)
	command.Flags().StringVar(&o.name, "name", "", "Name to give the approved Garden identity")
	command.Flags().StringVar(&deny, "deny", "", "Remove the pending request for CODE")
	return command
}

func runApprove(cmd *cobra.Command, o inviteOptions, rawCode string, deny bool, clock func() time.Time) error {
	var code string
	if rawCode != "" {
		var err error
		code, err = login.ParseCode(rawCode)
		if err != nil {
			return err
		}
		releaseOperation, err := lockOperation(filepath.Dir(o.gatewayConfig))
		if err != nil {
			return err
		}
		defer releaseOperation()
	}
	cfg, err := garden.LoadConfig(o.gatewayConfig)
	if err != nil {
		return fmt.Errorf("gateway configuration: %w", err)
	}
	if cfg.LoginsDir == "" {
		return errors.New("the gateway configuration needs logins_dir")
	}
	endpoint, _ := url.Parse(cfg.PublicEndpoint)
	ca, err := invite.LoadGatewayCA(cfg.TLSCertFile, endpoint.Hostname())
	if err != nil {
		return err
	}
	now := clock()
	caDigest := invite.CADigest(ca)
	pending, err := login.List(cfg.LoginsDir, caDigest, now)
	if err != nil {
		return fmt.Errorf("list login requests: %w", err)
	}
	out := cmd.OutOrStdout()
	if code == "" {
		if len(pending) == 0 {
			fmt.Fprintln(out, "no pending Garden logins")
		}
		for _, request := range pending {
			fmt.Fprintf(out, "%s  harness %s  age %s  expires %s  source %s\n",
				request.Code(), request.Harness, max(0, now.Sub(request.CreatedAt)).Round(time.Second),
				request.ExpiresAt.Format(time.RFC3339), request.Source)
		}
		return nil
	}

	request, err := matchLogin(pending, code)
	if err != nil {
		return err
	}
	if deny {
		if err := login.Deny(cfg.LoginsDir, request, clock()); err != nil {
			return err
		}
		fmt.Fprintf(out, "denied Garden login %s\n", code)
		return nil
	}

	clientKey, err := login.DecodeKey(request.PublicKey)
	if err != nil {
		return err
	}
	gatewayKey, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		return err
	}
	secret, err := login.Secret(gatewayKey, clientKey, clientKey, gatewayKey.PublicKey(), caDigest)
	if err != nil {
		return err
	}
	defer clear(secret)
	o.harness = request.Harness
	return issueIdentity(cmd, o, cfg, now, credentialDelivery{
		expiry:  request.ExpiresAt,
		isLogin: true,
		beforeIssue: func() error {
			if request.ExpiresAt.Sub(clock()) < login.ApprovalWindow {
				return login.ErrTooLate
			}
			return nil
		},
		stage: func(cred invite.Credential, issued *issuance, commit func(*os.File) error) error {
			record, err := invite.SealLogin(secret, cred.Plaintext, o.name, o.harness, issued.principal, request.ExpiresAt)
			if err != nil {
				return fmt.Errorf("seal login approval: %w", err)
			}
			approval := login.Approval{PublicKey: login.EncodeKey(gatewayKey.PublicKey()), Record: record}
			issued.withdrawApproval = func() error {
				return login.Withdraw(cfg.LoginsDir, request, approval, clock())
			}
			if err := login.Publish(cfg.LoginsDir, request, approval, clock, commit); err != nil {
				return fmt.Errorf("publish login approval: %w", err)
			}
			return nil
		},
		finish: func() { fmt.Fprintf(out, "approved Garden login %s as %s\n", code, o.name) },
	})
}

func matchLogin(pending []login.Request, code string) (login.Request, error) {
	var matched login.Request
	for _, request := range pending {
		if request.Code() != code {
			continue
		}
		if matched.ID != "" {
			return login.Request{}, errors.New("ambiguous Garden login code; ask the requester to start again")
		}
		matched = request
	}
	if matched.ID == "" {
		return login.Request{}, errors.New("unknown or expired Garden login code")
	}
	return matched, nil
}
