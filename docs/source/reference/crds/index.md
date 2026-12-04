# CRDs

This section provides the {term}`CRD` field reference for all Jumpstarter custom
resources. The documentation covers:

- [Client](client.md): Client identity and credentials
- [Exporter](exporter.md): {term}`Exporter` registration and status
- [ExporterAccessPolicy](exporteraccesspolicy.md): Access control policies for
  {term}`exporter`s
- [ExporterSet](exporterset.md): Virtual exporter pool scaling
- [HostAgent](hostagent.md): Off-cluster host that dials out to the controller
- [Lease](lease.md): {term}`Lease` reservations and lifecycle
- [VirtualTargetClass](virtualtargetclass.md): Virtual target backend profile
- [Jumpstarter](jumpstarter.md): {term}`Operator` deployment configuration

These references are useful for administrators deploying and managing the
Jumpstarter {term}`service`.

```{toctree}
:maxdepth: 1
:hidden:

client.md
exporter.md
exporteraccesspolicy.md
exporterset.md
hostagent.md
lease.md
virtualtargetclass.md
jumpstarter.md
```
