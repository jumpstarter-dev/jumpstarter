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

package v1alpha1

import (
	"strings"

	"k8s.io/apimachinery/pkg/api/meta"
)

// InternalSubject is the subject of the agent's internal token. It contains
// the object's UID, so deleting and recreating the HostAgent invalidates
// every token issued for the old object. Unlike Exporter and Client, it
// ignores migration annotations: a HostAgent is new in this API version and
// has nothing to migrate, and revocation must not depend on annotations.
func (h *HostAgent) InternalSubject() string {
	return strings.Join([]string{"hostagent", h.Namespace, h.Name, string(h.UID)}, ":")
}

// CredentialSecretName is the Secret holding the agent's token.
func (h *HostAgent) CredentialSecretName() string {
	return h.Name + "-hostagent"
}

// DialSubject is the subject of the agent's dial credential: the token a
// provisioner presents to open sessions to this agent. It is distinct from
// InternalSubject, so the agent's own token cannot dial and a dial token
// cannot act as the agent.
func (h *HostAgent) DialSubject() string {
	return strings.Join([]string{"hostagent-dial", h.Namespace, h.Name, string(h.UID)}, ":")
}

// DialCredentialSecretName is the Secret holding the dial credential.
func (h *HostAgent) DialCredentialSecretName() string {
	return h.Name + "-hostagent-dial"
}

// Usernames are the identities allowed to act as this agent.
func (h *HostAgent) Usernames(prefix string) []string {
	usernames := []string{prefix + h.InternalSubject()}
	if h.Spec.Username != nil {
		usernames = append(usernames, *h.Spec.Username)
	}
	return usernames
}

// IsConnected reports whether the agent holds a Listen stream.
func (h *HostAgent) IsConnected() bool {
	return meta.IsStatusConditionTrue(h.Status.Conditions, string(HostAgentConditionTypeConnected))
}
