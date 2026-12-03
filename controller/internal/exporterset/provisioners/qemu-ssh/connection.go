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
	"encoding/json"
	"errors"
	"fmt"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

// ConnectionConfig captures everything needed to reach an exporter's remote
// host over SSH: host, port, user, and the credentials Secret name. Deploy
// records it (inside a remoteRecord) on the Exporter CR before any remote
// containers exist; Cleanup reads it back verbatim. Teardown therefore
// reconnects with the exact details used to deploy, even if the
// VirtualTargetClass or ExporterSet parameters change in between — which
// previously caused Cleanup to SSH with the wrong user/port and silently orphan
// containers.
//
// It carries its own json tags (host/port/user/secret) so the stored annotation
// is stable and independent of the parameters schema, which names the host
// "name".
type ConnectionConfig struct {
	Host   string `json:"host"`
	Port   int    `json:"port"`
	User   string `json:"user"`
	Secret string `json:"secret"`
}

// validate reports whether every field needed to reconnect is set.
func (c ConnectionConfig) validate() error {
	switch {
	case c.Host == "":
		return errors.New("missing host")
	case c.Port == 0:
		return errors.New("missing port")
	case c.User == "":
		return errors.New("missing user")
	case c.Secret == "":
		return errors.New("missing credentials secret")
	}
	return nil
}

// remoteRecord is the single annotation Deploy writes to describe an exporter's
// remote instance: the SSH connection used to reach it and, once deployment
// completes, when. Its presence means Deploy connected and may have created
// resources; a zero DeployedAt marks a partial deploy that will be retried.
// Keeping both in one record means "deployed-at without a connection" is not
// representable.
type remoteRecord struct {
	ConnectionConfig
	DeployedAt time.Time `json:"deployedAt,omitzero"`
}

// recordFromExporter returns the remote record for the exporter.
//
// present is false when there is no record annotation, meaning Deploy never ran
// and there is nothing to clean up. When the annotation exists, present is true;
// err is non-nil if it is malformed or missing a required connection field, so
// the caller can tell a corrupt record (resources may exist) from an absent one.
func recordFromExporter(exporter *jumpstarterdevv1alpha1.Exporter) (remoteRecord, bool, error) {
	if exporter.Annotations == nil {
		return remoteRecord{}, false, nil
	}

	raw, ok := exporter.Annotations[AnnotationRemote]
	if !ok {
		return remoteRecord{}, false, nil
	}

	var rec remoteRecord
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return remoteRecord{}, true, fmt.Errorf("parse remote record: %w", err)
	}
	if err := rec.validate(); err != nil {
		return rec, true, fmt.Errorf("remote record invalid: %w", err)
	}
	return rec, true, nil
}
