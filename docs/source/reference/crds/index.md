# CRDs

This section provides the field reference for all Jumpstarter Custom Resource
Definitions ({term}`CRD`s). The documentation covers:

- [Client](client.md): {term}`Client` identity and credentials
- [Exporter](exporter.md): {term}`Exporter` registration and status
- [ExporterAccessPolicy](exporteraccesspolicy.md): Access control policies for
  exporters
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
