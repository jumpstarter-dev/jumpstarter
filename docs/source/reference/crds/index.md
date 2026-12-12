# CRDs

This section provides the {term}`CRD` field reference for all Jumpstarter custom
resources. The documentation covers:

- [Client](client.md): Client identity and credentials
- [Exporter](exporter.md): {term}`Exporter` registration and status
- [ExporterAccessPolicy](exporteraccesspolicy.md): Access control policies for
  {term}`exporter`s
- [ExporterClaim](exporterclaim.md): The exclusive hold of a {term}`lease`
  member on an {term}`exporter`
- [ExporterSet](exporterset.md): Virtual exporter pool scaling
- [Lease](lease.md): {term}`Lease` reservations and lifecycle
- [LeaseTemplate](leasetemplate.md): A named set of members for a
  {term}`lease` of several {term}`exporter`s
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
exporterclaim.md
exporterset.md
lease.md
leasetemplate.md
virtualtargetclass.md
jumpstarter.md
```
