# Talos Patching

This directory contains Kustomization patches that are added to the talhelper configuration file.

<https://www.talos.dev/v1.14/talos-guides/configuration/patching/>

## Patch Directories

Under this `patches` directory, there are several sub-directories that can contain patches that are added to the talhelper configuration file.
Each directory is optional and therefore might not be created by default.

* `global/`: patches that are applied to both the controller and worker configurations
* `controlplane/`: patches that are applied to the controller configurations
* `worker/`: patches that are applied to the worker configurations
* `${node-hostname}/`: patches that are applied to the node with the specified name

Talhelper applies the `controlPlane.patches` or `worker.patches` list first, then the node's own `patches`, then the top-level `patches`.
A node can override a value only when that value comes from the `controlPlane` or `worker` list.
