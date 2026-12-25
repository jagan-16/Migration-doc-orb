# Migration runbook

## 1. Inventory and method selection

Get one baseline from each engine. Retain output locally. Do not expose raw container inspect JSON, secrets, or company paths in a conversation.

```bash
docker context ls
docker --context desktop-linux ps -as
docker --context desktop-linux image ls
docker --context desktop-linux volume ls
docker --context desktop-linux system df
docker --context orbstack ps -as
docker --context orbstack image ls
docker --context orbstack volume ls
docker --context orbstack system df
```

Inspect metadata selectively.

```bash
docker --context desktop-linux ps -aq | while read -r id; do
  docker --context desktop-linux inspect --format '{{.Name}} AutoRemove={{.HostConfig.AutoRemove}} {{range .Mounts}}{{.Type}}:{{.Destination}} {{end}}' "$id"
done

docker --context desktop-linux volume ls -q | while read -r volume; do
  docker --context desktop-linux volume inspect --format '{{.Name}} Driver={{.Driver}} CustomOptions={{if .Options}}yes{{else}}no{{end}}' "$volume"
done
```

Check source and destination free space if required. A snapshot ordinarily shares parent layers and adds changed files, while exports and copies can still use significant space. Never assume system df lists all custom bind-backed volumes. Compare the actual volume names.

Use the native migration only if appropriate:

```bash
orb start
orb docker migrate --all
```

The native migration copies original data. Avoid automatically enabling OS-level Docker socket integration or importing daemon settings outside the requested scope. A partial native migration can create stopped containers with empty volumes and newer base images; inspect the evidence before using the fallback.

## 2. Local snapshot and transfer

Use the bundled script for routine local migrations. Run its plan first and apply after confirming allowed downtime. For a small, early-stage recovery, equivalent individual commands are:

```bash
docker --context desktop-linux stop -t 60 CONTAINER
docker --context desktop-linux commit CONTAINER migration-snapshot/CONTAINER:original
docker --context desktop-linux image save migration-snapshot/CONTAINER:original |
  docker --context orbstack image load
```

Substitute real names and check AutoRemove before stopping. The commit contains the existing root filesystem changes, including deletions, but excludes mounted volume contents. It can include confidential environment settings. Keep snapshots local. The script uses source-container-ID-scoped tags to avoid confusing snapshots of similarly named containers.

For image imports, restore exact source tags using save/load, never a pull or login simply to recover a local-only image. If save fails for a multi-platform index, inspect the locally available OS/architecture/variant and use that explicit platform:

```bash
docker --context desktop-linux image inspect --format '{{.Os}}/{{.Architecture}}{{if .Variant}}/{{.Variant}}{{end}}' IMAGE
docker --context desktop-linux image save --platform linux/arm64 IMAGE |
  docker --context orbstack image load
```

Use the actual platform; Intel and emulated AMD64 containers may require linux/amd64. A missing content digest can mean some image variants were never cached. The helper checks CLI support for the platform flag; older CLI versions fall back to the legacy save command. For an image-only retry run `python3 scripts/migrate.py images`. Try one image at a time; if necessary save its exact image ID and re-tag the loaded ID locally. Verify image IDs. The helper protects existing conflicting tags unless the user authorizes their individual replacement with --replace-image-tag TAG. Do not fetch different content as a substitute. A failed unused image import is distinct from a failed workload migration.

## 3. Volume data and metadata

Inventory volume associations from source inspect .Mounts; preserve exact names, including generated anonymous names. Inspect source.Driver, Labels and Options. For ordinary local volumes, create the same name and labels in OrbStack. Use a known local image with GNU tar, no network, no privileged flag, no new host bind mounts and no automatic registry pull. Mount the source read-only. Set volume-nocopy to prevent image defaults from being copied into empty volumes. Verify archives using a deterministic sort order and pax headers (exclude access and change time), retain file mode, UID/GID, mtime, ACLs and extended attributes when supported. A mismatch is a blocker for that workload; do not overwrite previously populated data.

For a local bind-backed volume, inspect the options locally. Typical options are type=none, o=bind and device=/Users/... . If the source and destination share that existing Mac path, recreate only the same volume options and labels. Do not print or access the path in the conversation. No data copy is necessary. Do not change ownership or permissions. If the source is attached to another filesystem or uses NFS/CIFS/remote storage, stop and design a separate migration with the user.

If a native migration left empty destination placeholders with wrong metadata, remove only identified, disposable OrbStack placeholders after checking that they are empty and no application container references them. Never use rm -v or change an existing bind-backed volume. Use the helper flags to name approved placeholders. The script will refuse to overwrite a nonempty volume whose data differs.

## 4. Recreate stopped containers

The original application config must be copied independently of the committed image. Preserve Config (entrypoint, command, environment, labels, user, cwd, health check, exposed ports) and HostConfig (port mappings, restart policies, resource limits, security, mount modes, logging). Use an explicit snapshot image reference, never a floating tag. Use the original volume names even for anonymous volumes. Retain typed mount options and original read-only state; add nocopy as a migration guard. Preserve existing bind mount source/destination and mode. The helper converts legacy binds to strict typed mounts without automatic host-directory creation. If a source path is missing in OrbStack, stop instead of creating a new host directory. Do not inspect host bind content. Preserve required custom bridge networks, labels, network options and IPAM, explicit static addresses and aliases. Built-in networks are provided by each engine; dynamic addresses/IDs can differ.

The helper creates containers using the Docker Engine API at the existing local OrbStack Unix socket. It does not alter the socket or grant new authority. It refuses shared container namespaces, volumes-from, legacy links, device bindings, non-bridge custom networks, and incompatible network definitions, because they need a tailored dependency or platform plan. Do not silently discard those fields.

If using Compose after migration, be mindful that compose up can recreate containers if it detects an image or configuration mismatch. Start the already migrated containers first; separately adapt Compose only if requested.

## 5. Verification and cutover

Use the bundled verify mode while both sets of application containers are stopped. Confirm the same source names and all requested volumes, matching snapshot IDs, source configuration and destination volume mounts. Confirm byte-level archive checksums for ordinary volumes; confirm labels and mount definitions for bind-backed volumes. Validate the engine-specific differences and report any missing tags individually. A snapshot preserves filesystem contents in new image layers, so its new container writable layer may correctly start at 0 B.

Then switch context and start required containers, if authorized:

```bash
docker context use orbstack
docker ps -a
docker volume ls
docker start CONTAINER
docker logs --tail 50 CONTAINER
```

Check actual application health or database queries, not just state. Existing port bindings may conflict if Docker Desktop or another application is listening. Existing Docker socket bind mounts grant access to the engine; verify their intended behavior before starting, and do not create a new socket symlink or expand access to make them work. Avoid starting two databases with the same bind-backed directory.

Rollback: stop the relevant OrbStack containers, restore the original context, and start the original Docker Desktop containers. Keep both copies until the user has independently validated the migration. Do not prune or uninstall without separate authorization.

## 6. Failure modes observed during a real migration

The following are operational facts from a migration of ten containers and twenty volumes. Names and locations are generalized so the workflow can be reused.

| Symptom | What it means | Recovery |
|---|---|---|
| Both engine connections return permission denied from the agent | CLI binary and context metadata are visible but the execution environment cannot access the local sockets | Use the user's own terminal or authorized app controls. Do not use sudo, chmod, a TCP socket or an unauthorized bypass. |
| `pull access denied` for a locally built image | Native migration attempted a registry pull instead of using cached content | Save/load the exact original local image or a snapshot. No registry login or pull is needed. |
| `skipping data: graph driver not supported` | The native migration skipped the original container writable diff | Commit stopped originals into local snapshots and recreate from those images. Copy volumes separately. |
| Recreated containers have 0 B writable layer after a native migration | The writable changes may be missing | Compare with source changes and image IDs. Use snapshots. A 0 B layer is normal only after its changes are already baked into the snapshot. |
| Native copy aborts around one-third completion, and newly created volumes show 0 B | A container or image failure prevented the volume stage | Copy ordinary volumes manually and verify their content. Recreate only explicitly identified incomplete destination containers. |
| Four base image IDs differ even though image tags match | A floating tag was pulled rather than the exact cached image | Copy exact source IDs or use snapshots for workloads and restore original tags separately. |
| Source Docker startup causes a workload to restart | The source became active again, potentially writing data | Recheck running state immediately before copying, inspect AutoRemove, stop affected workloads gracefully, and refresh their snapshots. |
| `system df` volume count differs from `volume ls` | Bind-backed volumes may not report ordinary local disk usage | Inspect all volume names and options. Preserve mount definitions rather than assuming missing data. |
| `type=none`, `o=bind` on a local volume | Persistent data is already backed by an existing Mac directory | Recreate the volume definition only, checking for a matching same-host path. Do not mount or copy the directory during migration. |
| `unable to create manifests file: NotFound: content digest ... not found` and `unrecognized image format` | A bulk multi-platform save failed and the loader received an invalid stream | Transfer locally cached platforms individually, using `save --platform`. Check both pipeline statuses; if necessary save the image ID and retag it. Report unresolved original tags without undoing verified container or volume restoration. |
| Native migration refuses because OrbStack contains data | Previous migration or preexisting workloads are present | Inventory existing data; resume only authorized same-name placeholders; never default to force or reset. |

Observed successful recovery: ten local snapshots transferred, seventeen standard volumes verified using matching archive checksums, three bind-backed volume definitions restored, and ten stopped containers recreated. The final bulk original-image export failed independently. Treat original image tag transfer as incomplete until individually checked. This historical result does not establish that every possible configuration will work.

## Official references

- https://docs.orbstack.dev/install
- https://docs.docker.com/reference/cli/docker/container/commit/
- https://docs.docker.com/engine/storage/volumes/
- https://docs.docker.com/reference/cli/docker/image/save/
- https://docs.docker.com/reference/cli/docker/image/load/
- https://docs.docker.com/reference/api/engine/
- https://github.com/orbstack/orbstack/issues/2412
- https://github.com/moby/moby/issues/50173
