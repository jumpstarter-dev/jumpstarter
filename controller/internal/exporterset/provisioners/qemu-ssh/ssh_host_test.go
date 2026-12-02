/*
Copyright 2026 The Jumpstarter Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package qemussh

import (
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strings"
	"testing"

	"github.com/pkg/sftp"
)

func TestIsNotExist_osErrNotExist(t *testing.T) {
	if !isNotExist(os.ErrNotExist) {
		t.Error("os.ErrNotExist should be recognised as not-exist")
	}
	if !isNotExist(fmt.Errorf("wrap: %w", os.ErrNotExist)) {
		t.Error("wrapped os.ErrNotExist should be recognised as not-exist")
	}
}

func TestIsNotExist_sftpNoSuchFile(t *testing.T) {
	// sftp.ErrSSHFxNoSuchFile is code 2.
	sftpErr := &sftp.StatusError{Code: uint32(sftp.ErrSSHFxNoSuchFile)}
	if !isNotExist(sftpErr) {
		t.Error("sftp ErrSSHFxNoSuchFile should be recognised as not-exist")
	}
}

func TestIsNotExist_otherErrors(t *testing.T) {
	if isNotExist(fmt.Errorf("permission denied")) {
		t.Error("permission-denied should not be recognised as not-exist")
	}
	if isNotExist(os.ErrPermission) {
		t.Error("os.ErrPermission should not be recognised as not-exist")
	}
}

func TestSanitizeDiff_redactsTokens(t *testing.T) {
	cases := []struct {
		name  string
		input string
		want  string
	}{
		{
			name:  "token field",
			input: `token: eyJhbGciOiJSUzI1NiJ9.abc`,
			want:  `token: [REDACTED]`,
		},
		{
			name:  "password field",
			input: `password: s3cret123`,
			want:  `password: [REDACTED]`,
		},
		{
			name:  "key equals",
			input: `SECRET_KEY=abcdef12345`,
			want:  `SECRET_KEY=[REDACTED]`,
		},
		{
			name:  "mixed case credential",
			input: `Credential: some-value`,
			want:  `Credential: [REDACTED]`,
		},
		{
			name:  "non-sensitive unchanged",
			input: `endpoint: https://example.com`,
			want:  `endpoint: https://example.com`,
		},
		{
			name:  "multiline with token",
			input: "endpoint: https://example.com\ntoken: abc123\nname: test",
			want:  "endpoint: https://example.com\ntoken: [REDACTED]\nname: test",
		},
		{
			name:  "multi-word secret fully redacted",
			input: `password: my secret value`,
			want:  `password: [REDACTED]`,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := SanitizeDiff(tc.input)
			if got != tc.want {
				t.Errorf("SanitizeDiff(%q) = %q, want %q", tc.input, got, tc.want)
			}
		})
	}
}

func TestSSHConnectConfig_defaultPort(t *testing.T) {
	cfg := SSHConnectConfig{
		Host: "example.com",
		User: "jumpstarter",
	}
	if cfg.Port != 0 {
		t.Errorf("Port = %d, want 0 (defaulted in Connect())", cfg.Port)
	}
}

func TestShellQuote_roundTripsThroughSh(t *testing.T) {
	args := []string{"plain", "with space", "it's", `back\slash`, "$HOME", "`id`", "a;b|c&&d", ""}
	quoted := make([]string, len(args))
	for i, a := range args {
		quoted[i] = shellQuote(a)
	}
	out, err := exec.Command("/bin/sh", "-c", `printf '%s\n' `+strings.Join(quoted, " ")).Output()
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.Split(strings.TrimSuffix(string(out), "\n"), "\n"); !slices.Equal(got, args) {
		t.Fatalf("sh saw %q, want %q", got, args)
	}
}
