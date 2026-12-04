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
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// HostAgentSpec defines the desired state of HostAgent.
type HostAgentSpec struct {
	// Username is an optional external (OIDC) identity allowed to act as this
	// agent, like Exporter.spec.username. Most agents use the minted token.
	Username *string `json:"username,omitempty"`

	// Capacity bounds what provisioners may place on this host.
	// +optional
	Capacity *HostAgentCapacity `json:"capacity,omitempty"`

	// Ports is the host port range that instances sharing this host's
	// network stack draw their per-instance ports from: each slot owns
	// perInstance consecutive ports starting at base + slot*perInstance.
	// +optional
	Ports *HostAgentPorts `json:"ports,omitempty"`

	// Multicast is the range per-instance multicast groups are drawn from,
	// so instances on this host never share a segment.
	// +optional
	Multicast *HostAgentMulticast `json:"multicast,omitempty"`
}

// HostAgentPorts is a host's per-instance port range.
type HostAgentPorts struct {
	// Base is the first port of slot 0's block. Default 22200.
	// +kubebuilder:validation:Minimum=1024
	// +kubebuilder:validation:Maximum=65535
	// +optional
	Base *int32 `json:"base,omitempty"`

	// PerInstance is the number of ports in each slot's block. Default 32.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=4096
	// +optional
	PerInstance *int32 `json:"perInstance,omitempty"`
}

// HostAgentMulticast is a host's per-instance multicast range.
type HostAgentMulticast struct {
	// Network is an IPv4 multicast CIDR. Default 239.255.0.0/16.
	// +kubebuilder:validation:Pattern=`^(22[4-9]|23[0-9])\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}/[0-9]{1,2}$`
	// +optional
	Network string `json:"network,omitempty"`
}

// HostAgentCapacity bounds the instances provisioners place on a host.
type HostAgentCapacity struct {
	// Instances is the maximum number of instances on this host.
	// +kubebuilder:validation:Minimum=0
	// +optional
	Instances *int32 `json:"instances,omitempty"`

	// Memory bounds the sum of the memory requested by instances.
	// +optional
	Memory *resource.Quantity `json:"memory,omitempty"`
}

// HostAgentConditionType defines the condition types for HostAgent resources.
type HostAgentConditionType string

const (
	// HostAgentConditionTypeConnected is True while the agent holds a Listen
	// stream to the controller.
	HostAgentConditionTypeConnected HostAgentConditionType = "Connected"
)

// HostAgentStatus defines the observed state of HostAgent.
type HostAgentStatus struct {
	// Conditions represent the latest available observations of the agent.
	Conditions []metav1.Condition `json:"conditions,omitempty" patchStrategy:"merge" patchMergeKey:"type"`
	// Credential is a reference to the Secret holding the agent's token.
	Credential *corev1.LocalObjectReference `json:"credential,omitempty"`
	// DialCredential is a reference to the Secret holding the token a
	// provisioner presents to open sessions to this agent.
	DialCredential *corev1.LocalObjectReference `json:"dialCredential,omitempty"`
	// Endpoint is the controller gRPC endpoint the agent should dial.
	Endpoint string `json:"endpoint,omitempty"`
	// LastSeen is when the agent last connected or reported status.
	LastSeen *metav1.Time `json:"lastSeen,omitempty"`
	// TokenExpiresAt is the expiry time of the internal credential token.
	TokenExpiresAt *metav1.Time `json:"tokenExpiresAt,omitempty"`

	// AgentVersion is the version the agent reported.
	AgentVersion string `json:"agentVersion,omitempty"`
	// OS is the operating system the agent reported, e.g. "macos".
	OS string `json:"os,omitempty"`
	// Arch is the CPU architecture the agent reported, e.g. "aarch64".
	Arch string `json:"arch,omitempty"`
	// UID is the Unix uid the agent runs as.
	UID *int64 `json:"uid,omitempty"`
	// BaseDir is the directory the agent confines file operations to.
	BaseDir string `json:"baseDir,omitempty"`
	// CPUs is the number of logical CPUs on the host.
	CPUs int32 `json:"cpus,omitempty"`
	// Memory is the physical memory of the host.
	Memory *resource.Quantity `json:"memory,omitempty"`
	// Instances are the instance directories present under BaseDir.
	Instances []string `json:"instances,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:printcolumn:name="Connected",type="string",JSONPath=".status.conditions[?(@.type==\"Connected\")].status"
// +kubebuilder:printcolumn:name="Instances",type="integer",JSONPath=".spec.capacity.instances",description="Instance limit"
// +kubebuilder:printcolumn:name="CPUs",type="integer",JSONPath=".status.cpus"
// +kubebuilder:printcolumn:name="Memory",type="string",JSONPath=".status.memory"
// +kubebuilder:printcolumn:name="Version",type="string",JSONPath=".status.agentVersion"
// +kubebuilder:printcolumn:name="Age",type="date",JSONPath=".metadata.creationTimestamp"

// HostAgent is a host outside the cluster that runs `jumpstarter-exec
// connect` (JEP-0021). The agent dials out to the controller, so
// off-cluster provisioners can manage a host that accepts no inbound
// connections. Deleting the HostAgent revokes its credential at once,
// because the object's UID is part of the token subject.
type HostAgent struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   HostAgentSpec   `json:"spec,omitempty"`
	Status HostAgentStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// HostAgentList contains a list of HostAgent.
type HostAgentList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []HostAgent `json:"items"`
}

func init() {
	SchemeBuilder.Register(&HostAgent{}, &HostAgentList{})
}
