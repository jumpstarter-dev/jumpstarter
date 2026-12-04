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
	"fmt"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	// DeploymentQuadlet runs each instance as a runtime and an exporter
	// container under Podman quadlets (the default).
	DeploymentQuadlet = "quadlet"

	// defaultCAConfigMap and defaultCAConfigMapKey mirror the ExporterSet
	// reconciler's defaults for the CA bundle that verifies the controller.
	defaultCAConfigMap    = "jumpstarter-service-ca-cert"
	defaultCAConfigMapKey = "ca.crt"
)

// ParseDeployment reads parameters.deployment, the way instances run on the
// host.
func ParseDeployment(mergedParameters map[string]any) (string, error) {
	switch v := mergedParameters["deployment"].(type) {
	case nil:
		return DeploymentQuadlet, nil
	case string:
		switch v {
		case "", DeploymentQuadlet:
			return DeploymentQuadlet, nil
		case DeploymentLaunchd, DeploymentSystemd:
			return v, nil
		}
		return "", fmt.Errorf("parameters.deployment %q is not supported (supported: %q, %q, %q)",
			v, DeploymentQuadlet, DeploymentLaunchd, DeploymentSystemd)
	default:
		return "", fmt.Errorf("parameters.deployment must be a string, got %T", v)
	}
}

// readHostAgent returns the HostAgent and its dial credential.
func (p *Provisioner) readHostAgent(
	ctx context.Context,
	namespace, name string,
) (*jumpstarterdevv1alpha1.HostAgent, string, error) {
	var agent jumpstarterdevv1alpha1.HostAgent
	if err := p.Client.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &agent); err != nil {
		return nil, "", fmt.Errorf("get HostAgent %s/%s: %w", namespace, name, err)
	}
	if agent.Status.DialCredential == nil {
		return &agent, "", fmt.Errorf("HostAgent %s/%s has no dial credential yet: %w",
			namespace, name, ErrHostUnavailable)
	}
	var secret corev1.Secret
	if err := p.Client.Get(ctx, client.ObjectKey{
		Namespace: namespace,
		Name:      agent.Status.DialCredential.Name,
	}, &secret); err != nil {
		return &agent, "", fmt.Errorf("get dial credential of HostAgent %s/%s: %w", namespace, name, err)
	}
	token, ok := secret.Data["token"]
	if !ok || len(token) == 0 {
		return &agent, "", fmt.Errorf("dial credential Secret %q has no token", secret.Name)
	}
	return &agent, string(token), nil
}

// readCABundle reads the CA bundle the same way the ExporterSet reconciler
// does, for Cleanup, which is not handed one.
func (p *Provisioner) readCABundle(
	ctx context.Context,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
) (string, error) {
	name, key := defaultCAConfigMap, defaultCAConfigMapKey
	if ref := vtc.Spec.CABundleConfigMapRef; ref != nil {
		name, key = ref.Name, "ca-bundle.crt"
		if ref.Key != "" {
			key = ref.Key
		}
	}
	var cm corev1.ConfigMap
	if err := p.Client.Get(ctx, client.ObjectKey{Name: name, Namespace: vtc.Namespace}, &cm); err != nil {
		return "", fmt.Errorf("get CA bundle ConfigMap %q: %w", name, err)
	}
	ca, ok := cm.Data[key]
	if !ok {
		return "", fmt.Errorf("CA bundle ConfigMap %q missing key %q", name, key)
	}
	return ca, nil
}

// connectAgent is overridable in tests.
var connectAgent = func(cfg AgentConnectConfig) (RemoteHost, error) {
	return ConnectAgent(cfg)
}

// deployViaAgent is Deploy for transport agent (JEP-0021):
//  1. Read the HostAgent and its dial credential
//  2. Under the host's lock, check health and capacity, choose a slot and
//     record the assignment on the Exporter before touching the host
//  3. Deploy the instance through the agent
//  4. Mark the Exporter deployed
func (p *Provisioner) deployViaAgent(
	ctx context.Context,
	es *virtualtargetv1alpha1.ExporterSet,
	mergedParameters map[string]any,
	images *virtualtargetv1alpha1.ImageOverrides,
	exporter *jumpstarterdevv1alpha1.Exporter,
	caBundle string,
	host HostConfig,
) error {
	logger := log.FromContext(ctx)

	deployment, err := ParseDeployment(mergedParameters)
	if err != nil {
		return err
	}
	_, native := nativeFlavourFor(deployment)
	var np NativeParams
	if native {
		if np, err = ParseNative(deployment, mergedParameters); err != nil {
			return err
		}
	}
	memoryBytes, err := requestedMemoryBytes(mergedParameters)
	if err != nil {
		return err
	}
	agent, dialToken, err := p.readHostAgent(ctx, es.Namespace, host.Name)
	if err != nil {
		return err
	}
	ranges, err := hostRangesFor(agent)
	if err != nil {
		return err
	}

	// Connect first: placement may need to remove orphaned instances.
	conn, err := connectAgent(AgentConnectConfig{
		ControllerEndpoint: exporter.Status.Endpoint,
		CABundle:           caBundle,
		Namespace:          es.Namespace,
		Name:               host.Name,
		DialToken:          dialToken,
	})
	if err != nil {
		return err
	}
	defer conn.Close() //nolint:errcheck

	var inst nativeInstance
	var pl placement
	if err := func() error {
		unlock := lockHost(es.Namespace, host.Name)
		defer unlock()
		if err := checkAgentHealthy(agent, time.Now()); err != nil {
			return err
		}
		others, err := p.exportersOnHost(ctx, es.Namespace, host.Name)
		if err != nil {
			return err
		}
		if native {
			if err := p.removeOrphans(ctx, conn, agent, deployment, exporter, others); err != nil {
				return err
			}
		}
		if pl, err = planPlacement(agent, exporter, others, memoryBytes); err != nil {
			return err
		}
		if err := ranges.slotFits(pl.Slot); err != nil {
			return err
		}
		var extra map[string]string
		if native {
			if inst, err = nativeTarget(agent, deployment, exporter.Name, np); err != nil {
				return err
			}
			extra = map[string]string{
				AnnotationDeployment:  deployment,
				AnnotationInstanceDir: inst.Dir,
				AnnotationService:     inst.Service,
			}
		}
		return p.recordAgentAssignment(ctx, exporter, host.Name, pl, extra)
	}(); err != nil {
		return fmt.Errorf("place %s on host agent %s: %w", exporter.Name, host.Name, err)
	}

	logger.Info("deploying exporter through host agent",
		"exporter", exporter.Name, "hostagent", host.Name, "slot", pl.Slot, "deployment", deployment)

	if native {
		err = p.deployNative(ctx, conn, es, mergedParameters, exporter, caBundle, inst, np,
			nativeEnv(inst, pl.Slot, ranges))
	} else {
		err = p.deployInstance(ctx, conn, es, mergedParameters, images, exporter, caBundle)
	}
	if err != nil {
		return err
	}

	if err := p.markDeployed(ctx, exporter); err != nil {
		return fmt.Errorf("mark exporter %s deployed: %w", exporter.Name, err)
	}
	return nil
}

// removeOrphans removes instances the host reports that no Exporter on it
// accounts for. They may still hold ports, memory and a runtime directory,
// so placement does not proceed until they are gone. The agent's report can
// lag by up to its reporting interval, so an instance that was just torn
// down may be removed again, which is harmless.
func (p *Provisioner) removeOrphans(
	ctx context.Context,
	conn RemoteHost,
	agent *jumpstarterdevv1alpha1.HostAgent,
	deployment string,
	exporter *jumpstarterdevv1alpha1.Exporter,
	assigned []jumpstarterdevv1alpha1.Exporter,
) error {
	if len(agent.Status.Instances) == 0 || agent.Status.BaseDir == "" || agent.Status.UID == nil {
		return nil
	}
	known := map[string]bool{exporter.Name: true}
	for _, e := range assigned {
		known[e.Name] = true
	}
	for _, name := range agent.Status.Instances {
		if known[name] {
			continue
		}
		if err := p.removeOrphan(ctx, conn, deployment, agent.Status.BaseDir, *agent.Status.UID, name); err != nil {
			return fmt.Errorf("%w: %w", err, ErrHostUnavailable)
		}
	}
	return nil
}

// cleanupViaAgent is Cleanup for an exporter deployed through a host agent.
// Like the SSH path, it gives up (and lets the finalizer clear) when the
// host cannot be reached, rather than wedging the ExporterSet.
func (p *Provisioner) cleanupViaAgent(
	ctx context.Context,
	es *virtualtargetv1alpha1.ExporterSet,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	exporter *jumpstarterdevv1alpha1.Exporter,
	hostName string,
) error {
	logger := log.FromContext(ctx).WithValues("exporter", exporter.Name, "hostagent", hostName)

	_, dialToken, err := p.readHostAgent(ctx, es.Namespace, hostName)
	if err != nil {
		if apierrors.IsNotFound(err) {
			logger.Error(err, "host agent or its dial credential is gone, skipping remote teardown")
			return nil
		}
		return fmt.Errorf("read host agent for cleanup: %w", err)
	}
	caBundle, err := p.readCABundle(ctx, vtc)
	if err != nil {
		return fmt.Errorf("read CA bundle for cleanup: %w", err)
	}

	conn, err := connectAgent(AgentConnectConfig{
		ControllerEndpoint: exporter.Status.Endpoint,
		CABundle:           caBundle,
		Namespace:          es.Namespace,
		Name:               hostName,
		DialToken:          dialToken,
	})
	if err != nil {
		logger.Error(err, "host agent connect for cleanup failed")
		return nil
	}
	defer conn.Close() //nolint:errcheck

	if d := exporter.Annotations[AnnotationDeployment]; d != "" {
		p.teardownNative(ctx, conn, d, exporter.Name,
			exporter.Annotations[AnnotationService], exporter.Annotations[AnnotationInstanceDir])
	} else {
		p.teardownInstance(ctx, conn, exporter.Name)
	}
	logger.Info("cleaned up exporter through host agent")
	return nil
}
