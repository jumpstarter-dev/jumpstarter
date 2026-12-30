# Production

For production deployments, install Jumpstarter on a Kubernetes or OpenShift
cluster using the Jumpstarter {term}`operator`.

## Prerequisites

- A Kubernetes or OpenShift cluster
- `kubectl` (or `oc`) configured for your cluster
- Cluster-admin permissions (required to install {term}`CRD`s and operator RBAC)
- A DNS domain for Jumpstarter {term}`service` endpoints (for example,
  `jumpstarter.example.com`)
- An ingress controller on Kubernetes, or Routes on OpenShift
- cert-manager installed in the cluster when `spec.certManager.enabled` is
  `true`, as in the examples below

```{note}
`spec.baseDomain` creates these service hostnames with
`jumpstarter.example.com`:
- `grpc.jumpstarter.example.com`
- `router-0.jumpstarter.example.com`, one `router-<N>` name per {term}`router` replica
- `login.jumpstarter.example.com`
- `telemetry.jumpstarter.example.com` (when telemetry is enabled)
```

## Install

### Install the Operator

Apply the operator installer from a release asset:

```{code-block} console
$ kubectl apply -f https://github.com/jumpstarter-dev/jumpstarter/releases/download/v0.10.0/operator-installer.yaml
$ kubectl wait --namespace jumpstarter-operator-system \
    --for=condition=available deployment/jumpstarter-operator-controller-manager \
    --timeout=120s
```

Alternatively, install via OLM or OperatorHub:

```{tab} Kubernetes
Install from [OperatorHub](https://operatorhub.io/operator/jumpstarter-operator).
Requires OLM to be installed in your cluster.
```

```{tab} OpenShift
1. Go to **Operators -> OperatorHub** in the web console.
2. Search for **Jumpstarter Operator** and install it.
3. Verify: `oc get csv -n openshift-operators | grep jumpstarter`

Or via CLI subscription:

    apiVersion: operators.coreos.com/v1alpha1
    kind: Subscription
    metadata:
      name: jumpstarter-operator
      namespace: openshift-operators
    spec:
      channel: alpha
      name: jumpstarter-operator
      source: community-operators
      sourceNamespace: openshift-marketplace
      installPlanApproval: Automatic
```

#### Follow `main`

To try changes before they are released, subscribe to the `unstable` channel
of the catalog that CI publishes from every commit on `main`. Each update
moves the operator, and with it the {term}`controller` and
router, to the latest `main` build. These builds have passed CI but
not a release; do not run them in production.

```{code-block} yaml
apiVersion: operators.coreos.com/v1alpha1
kind: CatalogSource
metadata:
  name: jumpstarter-unstable
  namespace: olm # openshift-marketplace on OpenShift
spec:
  sourceType: grpc
  image: quay.io/jumpstarter-dev/jumpstarter-operator-catalog:unstable
  displayName: Jumpstarter (unstable)
  updateStrategy:
    registryPoll:
      interval: 1h
---
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: jumpstarter-operator
  namespace: operators # openshift-operators on OpenShift
spec:
  channel: unstable
  name: jumpstarter-operator
  source: jumpstarter-unstable
  sourceNamespace: olm # openshift-marketplace on OpenShift
  installPlanApproval: Automatic
```

### Create a Namespace

```{code-block} console
$ kubectl create namespace jumpstarter-lab
```

### Create a Jumpstarter Custom Resource

The operator reconciles the `Jumpstarter` {term}`CR` and creates Deployments,
Services, and networking resources for controller/router/login
endpoints.

The operator runs the controller and router images of
its own release and moves them along when the operator is upgraded. Set
`spec.controller.image` and `spec.routers.image` only to run a different build.

````{tab} Kubernetes
```{code-block} yaml
apiVersion: operator.jumpstarter.dev/v1alpha1
kind: Jumpstarter
metadata:
  name: jumpstarter
  namespace: jumpstarter-lab
spec:
  baseDomain: jumpstarter.example.com
  certManager:
    enabled: true
  controller:
    replicas: 1
    grpc:
      endpoints:
        - address: grpc.jumpstarter.example.com:443
          ingress:
            enabled: true
            class: nginx
    login:
      endpoints:
        - address: login.jumpstarter.example.com:443
          ingress:
            enabled: true
            class: nginx
  routers:
    replicas: 1
    grpc:
      endpoints:
        - address: router.jumpstarter.example.com:443
          ingress:
            enabled: true
            class: nginx
```
````

````{tab} OpenShift
```{code-block} yaml
apiVersion: operator.jumpstarter.dev/v1alpha1
kind: Jumpstarter
metadata:
  name: jumpstarter
  namespace: jumpstarter-lab
spec:
  baseDomain: jumpstarter.example.com
  certManager:
    enabled: true
  controller:
    replicas: 1
    grpc:
      endpoints:
        - address: grpc.jumpstarter.example.com:443
          route:
            enabled: true
    login:
      endpoints:
        - address: login.jumpstarter.example.com:443
          route:
            enabled: true
  routers:
    replicas: 1
    grpc:
      endpoints:
        - address: router.jumpstarter.example.com:443
          route:
            enabled: true
```
````

If you set them, use controller and router images from the same release as
the operator: it starts the routers with a `-config-file` option that
router images from earlier releases do not accept.

```{code-block} console
$ kubectl apply -f jumpstarter.yaml
```

## Verify

````{tab} Kubernetes
```{code-block} console
$ kubectl get jumpstarter -n jumpstarter-lab
$ kubectl get deploy,svc,ingress -n jumpstarter-lab
```
````

````{tab} OpenShift
```{code-block} console
$ kubectl get jumpstarter -n jumpstarter-lab
$ kubectl get deploy,svc,route -n jumpstarter-lab
```

Ensure DNS is configured so route hostnames resolve correctly.
````

## Configuration

### TLS and gRPC

Jumpstarter uses {term}`gRPC` for communication, which requires HTTP/2 support.
The operator configures TLS passthrough at the ingress or route for
gRPC endpoints and edge TLS termination for login endpoints.

```{note}
When using ingress-nginx, enable
[`--enable-ssl-passthrough`](https://kubernetes.github.io/ingress-nginx/user-guide/cli-arguments/)
on the ingress controller.
```

The controller, routers, and telemetry share the same gRPC configuration
fields. The operator uses `spec.controller.grpc.keepalive` for both the
controller and routers. It currently ignores `spec.routers.grpc.keepalive`
and `spec.telemetry.grpc.keepalive`.

With a configured or auto-detected `baseDomain`, the operator generates a
gRPC endpoint for each enabled service with an empty endpoint list. It also
fills in missing addresses before issuing certificates. The default hostnames
are `grpc.<baseDomain>`, `router-<replica>.<baseDomain>`, and
`telemetry.<baseDomain>`. Additional entries with omitted addresses get an
index, for example `telemetry-1.<baseDomain>`.

The operator preserves explicit addresses and enabled networking methods.
If no method is enabled, it selects the first available option in this order:
Route, Ingress, ClusterIP. This also applies to explicit addresses without a
base domain. IP addresses default to ClusterIP because host-based routing
requires a DNS name. If the operator cannot derive the first endpoint's
address or a hostname required by a Route or Ingress, reconciliation
reports an error.

Controller, router, and telemetry gRPC endpoints can each expose multiple
LoadBalancers and NodePorts. The first address is advertised to clients.
Each LoadBalancer listens on `loadBalancer.port` if set, otherwise on the port
in `address`, or on 443 when both omit the port. An address without a port
uses the LoadBalancer listener port when enabled and 443 otherwise.
If you specify different ports in both fields, the operator preserves the
advertised address and logs a warning. Make sure an external proxy forwards
that port to the listener.

```{note}
When upgrading from an earlier 0.10 release candidate, check controller and
router LoadBalancer ports. Earlier versions used 8082 and 8083 respectively,
even when a different listener port was configured. To retain those ports,
set both the address port and `loadBalancer.port` accordingly.

The first controller endpoint keeps the `controller-grpc` name. Further
entries use `controller-grpc-1`, `controller-grpc-2`, and so on. Adding or
reordering entries can provision new LoadBalancers or change which address
each one serves. Verify external IPs and DNS records after the change.

If an earlier RC already allocated a requested NodePort to a LoadBalancer,
choose a free NodePort and update any clients or forwarding rules that use it.
The operator preserves the existing LoadBalancer allocation. Before rolling
back to an earlier RC, remove the explicit NodePort from endpoints that also
enable a LoadBalancer and wait for reconciliation to finish.
```

### OAuth and OIDC

Configure through `spec.authentication.jwt` in the `Jumpstarter` CR. The
operator applies this to controller runtime settings but does
not install your {term}`OIDC` provider. See
[Authentication](../../configuration/authentication.md) for examples.

### Telemetry endpoints

{term}`Exporter`s and `jmp shell` connect **directly** to the telemetry gRPC endpoint
returned by the controller's `GetServiceEndpoints` RPC. They do not tunnel
telemetry through the controller or router, so its DNS name and port must be
reachable from both {term}`client`s and exporters, including those outside Kubernetes.

Enable telemetry with `spec.telemetry.enabled: true`. When a base domain is
available, the operator advertises `telemetry.<baseDomain>` by default.
Otherwise, set the first endpoint's address explicitly. Telemetry uses the
same endpoint fields as the controller.

```yaml
spec:
  baseDomain: jumpstarter.example.com
  certManager:
    enabled: true
  telemetry:
    enabled: true
    grpc:
      endpoints:
        - address: telemetry.jumpstarter.example.com:443
          ingress:
            enabled: true
            class: nginx
```

Replace `ingress` with `route: {enabled: true}` on OpenShift. Ingress and Route
use TLS passthrough, including for the long-lived exporter metrics stream.
Configure DNS to point at your ingress/router or external service address.

NodePort, LoadBalancer, and ClusterIP are also supported:

```yaml
# Under spec.telemetry.grpc:
endpoints:
  - address: telemetry.jumpstarter.example.com:30015
    nodeport:
      enabled: true
      port: 30015
```

For a LoadBalancer use `loadBalancer: {enabled: true, port: 443}` and advertise
`:443`. The advertised port must match what the caller actually reaches; for
example, kind can map a NodePort to a different host port.
With ClusterIP, whether selected explicitly or by default, off-cluster
callers need DNS and a proxy or another route to the Service. Advertise the
reachable hostname and port. The operator never generates a `.svc` address
for discovery.

Explicit NodePorts must be unique across the controller, login, router replicas,
and telemetry. Login supports one enabled NodePort endpoint.
Changing or reordering explicit NodePorts recreates the affected Services
before assigning the ports, briefly interrupting their connections. Automatically allocated ports and suspended router Services
are preserved.

The controller advertises only the first address. Clients do not fail over
automatically to additional endpoints.

Cert-manager certificates include all configured endpoint hostnames. External
issuers omit the automatically added internal service names. Without cert-manager,
set `spec.telemetry.grpc.tls.certSecret` to a TLS Secret valid for the advertised
hostname; include `ca.crt` for a private CA. The controller supplies the CA and a
short-lived telemetry token to authenticated callers. Changing an advertised
address requires restarting existing callers to move their telemetry channels.

Only the TLS gRPC ingestion port is exposed. HTTP `/metrics`, `/healthz`, and
`/readyz` remain on the internal `jumpstarter-telemetry` ClusterIP service (port
8080). Removed endpoints and disabled networking methods are cleaned up by the
operator; disabling telemetry removes its exposure resources too.

### cert-manager

Set `spec.certManager.enabled: true` for operator-managed certificates.

````{tab} Self-signed
```{code-block} yaml
spec:
  certManager:
    enabled: true
    server:
      selfSigned:
        enabled: true
```

Creates: `<name>-selfsigned-issuer`, `<name>-ca`, `<name>-ca-issuer`,
`<name>-controller-tls`, `<name>-router-<replica>-tls`, and
`<name>-telemetry-tls` when telemetry is enabled.
````

````{tab} External issuer
```{code-block} yaml
spec:
  certManager:
    enabled: true
    server:
      issuerRef:
        name: my-cluster-issuer
        kind: ClusterIssuer
```
````

````{tab} ACME
```{code-block} yaml
spec:
  controller:
    login:
      endpoints:
        - address: login.jumpstarter.example.com:443
          ingress:
            enabled: true
            class: nginx
            annotations:
              cert-manager.io/cluster-issuer: letsencrypt-prod
```
````

### GitOps

Use the operator installer and manage your `Jumpstarter` CR
declaratively in GitOps flows.

`jmp admin apply -f <file>` sends manifests of Jumpstarter resources, such as
clients, exporters, and {term}`ExporterSet`s, to the cluster with a server-side apply,
so applying the same file again updates them in place.

### Operator Behavior

- If `spec.baseDomain` is empty on OpenShift, the operator auto-detects
  the cluster domain.
- If no endpoint service type is enabled, the operator auto-selects:
  route, then ingress, then clusterIP.
- Controller and router auth secrets persist across CR
  deletion/recreation.
- Router replicas are one Deployment per replica; `$(replica)`
  placeholders are substituted per replica.
- Router pods run as the `<name>-router` ServiceAccount, which has no
  Role bound to it, and get no Kubernetes API token: they read their settings
  from the `jumpstarter-controller` ConfigMap, mounted as a file. Attach any
  image pull secret the router image needs to this ServiceAccount.
- `spec.controller.replicas` values above 1 are clamped to 1, with a
  `ReplicasClamped` warning event: the controller does not support
  high availability yet.
- `replicas: 0` on the controller, the routers, or telemetry
  suspends that component: its Deployments scale to zero pods, and its Services
  and certificates are kept. Suspended routers and telemetry are also removed
  from the controller configuration, so connections through the routers,
  or exporter metric streams, fail until the component is resumed.
- The controller, router, and telemetry Deployments are created
  once their TLS Secret exists; until then the operator emits a
  `WaitingForTLSSecret` event.
- A renewed TLS certificate triggers a rolling restart of the Deployments that
  use it, and a change to the controller configuration restarts the
  controller.

For the full `Jumpstarter` CRD field reference, see the
[CRDs](../../../reference/crds/index.md).
