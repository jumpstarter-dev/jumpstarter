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
	"context"
	"errors"
	"fmt"
	"strconv"
	"sync"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"k8s.io/apimachinery/pkg/api/resource"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const (
	// AnnotationTransport records the transport an exporter was deployed
	// with. It is written only for transport agent, so exporters deployed
	// over SSH carry exactly the annotations they always have.
	AnnotationTransport = "qemu-ssh.jumpstarter.dev/transport"

	// AnnotationMemory records the memory, in bytes, an exporter requested
	// on its host, for capacity accounting across ExporterSets.
	AnnotationMemory = "qemu-ssh.jumpstarter.dev/memory"

	// AnnotationSlot records the exporter's slot on its host: the lowest
	// index not used by another exporter there. Instances that share a
	// network stack derive per-instance ports from it.
	AnnotationSlot = "qemu-ssh.jumpstarter.dev/slot"

	// agentStaleAfter is how old a HostAgent's lastSeen may be before the
	// provisioner stops placing on it. The agent reports every 30 seconds.
	agentStaleAfter = 90 * time.Second
)

// ErrHostUnavailable means a host cannot take an instance now: its agent is
// disconnected or stale, or it is at capacity. Deploy returns it and the
// reconciler retries later.
var ErrHostUnavailable = errors.New("host cannot take an instance")

// hostLocks serializes the capacity check and host assignment per host, so
// two ExporterSets sharing a host cannot both take its last slot. The
// provisioner runs as one leader-elected process, so a process-local lock
// is enough.
var hostLocks sync.Map // namespace/name -> *sync.Mutex

func lockHost(namespace, name string) func() {
	v, _ := hostLocks.LoadOrStore(namespace+"/"+name, &sync.Mutex{})
	mu := v.(*sync.Mutex)
	mu.Lock()
	return mu.Unlock
}

// placement is where and how an exporter sits on a host.
type placement struct {
	Slot        int
	MemoryBytes int64
}

// requestedMemoryBytes reads parameters.resources.memory: a Kubernetes
// quantity ("8Gi") or a number of MiB (QEMU's default unit). Zero when unset.
func requestedMemoryBytes(mergedParameters map[string]any) (int64, error) {
	resources, _ := mergedParameters["resources"].(map[string]any)
	switch v := resources["memory"].(type) {
	case nil:
		return 0, nil
	case float64:
		return int64(v) << 20, nil
	case string:
		q, err := resource.ParseQuantity(v)
		if err != nil {
			return 0, fmt.Errorf("parameters.resources.memory %q: %w", v, err)
		}
		return q.Value(), nil
	default:
		return 0, fmt.Errorf("parameters.resources.memory has unsupported type %T", v)
	}
}

// checkAgentHealthy refuses a HostAgent that is not connected, or has not
// been heard from recently.
func checkAgentHealthy(agent *jumpstarterdevv1alpha1.HostAgent, now time.Time) error {
	if !agent.IsConnected() {
		return fmt.Errorf("host agent %s/%s is not connected: %w",
			agent.Namespace, agent.Name, ErrHostUnavailable)
	}
	if agent.Status.LastSeen == nil || now.Sub(agent.Status.LastSeen.Time) > agentStaleAfter {
		return fmt.Errorf("host agent %s/%s has not reported since %v: %w",
			agent.Namespace, agent.Name, agent.Status.LastSeen, ErrHostUnavailable)
	}
	return nil
}

// planPlacement decides the exporter's slot on agent's host, or refuses it
// when the host is at capacity. others are the exporters already assigned
// to that host; an exporter retrying its own deploy keeps its slot.
func planPlacement(
	agent *jumpstarterdevv1alpha1.HostAgent,
	exporter *jumpstarterdevv1alpha1.Exporter,
	others []jumpstarterdevv1alpha1.Exporter,
	memoryBytes int64,
) (placement, error) {
	used := map[int]bool{}
	var count int
	var memory int64
	for _, o := range others {
		if o.Namespace == exporter.Namespace && o.Name == exporter.Name {
			continue
		}
		count++
		if s, err := strconv.Atoi(o.Annotations[AnnotationSlot]); err == nil {
			used[s] = true
		}
		if m, err := strconv.ParseInt(o.Annotations[AnnotationMemory], 10, 64); err == nil {
			memory += m
		}
	}

	if c := agent.Spec.Capacity; c != nil {
		if c.Instances != nil && int32(count) >= *c.Instances {
			return placement{}, fmt.Errorf("host agent %s/%s is at its limit of %d instances: %w",
				agent.Namespace, agent.Name, *c.Instances, ErrHostUnavailable)
		}
		if c.Memory != nil && memory+memoryBytes > c.Memory.Value() {
			return placement{}, fmt.Errorf(
				"host agent %s/%s has %s of memory: %s placed, %s requested: %w",
				agent.Namespace, agent.Name, c.Memory.String(),
				resource.NewQuantity(memory, resource.BinarySI).String(),
				resource.NewQuantity(memoryBytes, resource.BinarySI).String(),
				ErrHostUnavailable)
		}
	}

	slot := 0
	if s, err := strconv.Atoi(exporter.Annotations[AnnotationSlot]); err == nil && !used[s] {
		slot = s
	} else {
		for used[slot] {
			slot++
		}
	}
	return placement{Slot: slot, MemoryBytes: memoryBytes}, nil
}

// exportersOnHost lists the exporters in namespace assigned to the HostAgent
// named host, across every ExporterSet.
func (p *Provisioner) exportersOnHost(
	ctx context.Context,
	namespace, host string,
) ([]jumpstarterdevv1alpha1.Exporter, error) {
	var list jumpstarterdevv1alpha1.ExporterList
	if err := p.Client.List(ctx, &list, client.InNamespace(namespace)); err != nil {
		return nil, fmt.Errorf("list exporters: %w", err)
	}
	var on []jumpstarterdevv1alpha1.Exporter
	for _, e := range list.Items {
		if e.Annotations[AnnotationTransport] == TransportAgent && e.Annotations[AnnotationHost] == host {
			on = append(on, e)
		}
	}
	return on, nil
}

// recordAgentAssignment persists the host assignment of an agent-deployed
// exporter before anything is created on the host, so Cleanup can always
// find it. Like recordHostAssignment, it patches only its annotations.
func (p *Provisioner) recordAgentAssignment(
	ctx context.Context,
	exporter *jumpstarterdevv1alpha1.Exporter,
	host string,
	pl placement,
	extra map[string]string,
) error {
	patch := client.MergeFrom(exporter.DeepCopy())
	if exporter.Annotations == nil {
		exporter.Annotations = make(map[string]string)
	}
	for k, v := range extra {
		exporter.Annotations[k] = v
	}
	exporter.Annotations[AnnotationHost] = host
	exporter.Annotations[AnnotationTransport] = TransportAgent
	exporter.Annotations[AnnotationSlot] = strconv.Itoa(pl.Slot)
	exporter.Annotations[AnnotationMemory] = strconv.FormatInt(pl.MemoryBytes, 10)
	return p.Client.Patch(ctx, exporter, patch)
}
