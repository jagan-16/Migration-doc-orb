---
name: docker-to-orbstack
description: Migrate Docker Desktop containers, local images, named and anonymous volumes, and container settings to OrbStack on macOS. Use for an initial migration, recovery after a partial migration, or verification when the user needs to preserve container files and database data without changing the originals.
---

# Docker Desktop to OrbStack

Copy the complete Docker workload into OrbStack, verify it, and retain Docker Desktop as a rollback copy. Keep application containers stopped on the destination until the user is ready to test or switch over. Do not uninstall Docker Desktop, prune its data, alter credentials, escalate privileges, expose the Docker API over TCP, modify socket permissions, or edit application files as part of this task.

## Workflow

1. Confirm the server identities using `docker context ls`, `docker --context desktop-linux info --format '{{.ID}} {{.ServerVersion}}'`, and the equivalent command for OrbStack. Start OrbStack or ask the user to open it if necessary. Use explicit contexts throughout. If access fails, report the specific blocker and give a single local terminal workflow; do not bypass the sandbox.
2. Read [the migration runbook](references/migration.md). Inventory both engines in one pass. Include stopped containers, image IDs/platforms, volume labels/options, mounts, required networks, restart policies, and container writable-layer sizes. Keep environment values, local paths, and credentials out of the chat log. Use the bundled read-only plan:

   ```bash
   python3 scripts/migrate.py plan
   ```

3. Choose the migration method:
   - OrbStack's native `orb docker migrate --all` is useful for an empty destination when its copy is acceptable and can be verified. It can silently skip writable-layer data, abort before copying volumes, or pull newer images.
   - Prefer the local snapshot-and-transfer workflow when all files, exact locally cached images, and persistent data must survive. Use it for a partial native migration too. It works with ordinary local volumes and existing Mac bind-backed local volumes.
4. Before any copy, check that source application containers can be stopped gracefully. Avoid stopping an AutoRemove container; stopping it can delete it. Explain downtime and stop only the workloads authorized for migration. Preserve source configuration and leave the source volumes mounted read-only in any migration helpers.
5. Run the bundled copy workflow from the skill folder using an existing trusted image containing GNU tar, for example:

   ```bash
   python3 scripts/migrate.py apply --helper-image postgres:16
   ```

   The helper uses the local Docker CLI and Unix socket, snapshots containers, copies volume contents with metadata checks, recreates required bridge networks and stopped containers, and restores locally available image tags. It never starts application containers. It refuses unknown destination conflicts and specialized storage or cross-container namespace configurations that require a tailored approach. For a failed native migration, use the individually named `--replace-placeholder NAME` and `--replace-empty-volume NAME` options only after identifying the migration-created artifacts and verifying they are disposable. No source deletion is permitted. Use `--replace-image-tag TAG` only for a reviewed destination tag with a different image ID. See `--help` for options. If only image tags remain incomplete, run `python3 scripts/migrate.py images`; it retries cached image transfers without touching containers or volumes.
6. Verify all requested resources. Compare source container names, snapshot IDs, entrypoints, commands, environment (in memory only), ports, restart policies, mounts, networks, and volume metadata/content. Run:

   ```bash
   python3 scripts/migrate.py verify --helper-image postgres:16
   ```

   Report missing original image tags separately from container and volume results. Do not claim success solely from a count or a native migration progress indicator. If a snapshot, mount, network or archive checksum fails, stop before starting that workload and diagnose the issue. Retain originals.
7. Once the user approves the cutover, use `docker context use orbstack` and start only the needed workloads after checking original services are stopped and the mounts/ports are correct. Test application and database health. Roll back with `docker context use desktop-linux` and the original containers. Never run both instances of a database against the same Mac bind directory.

## Safety and scope

- Local snapshots can contain secrets embedded in environment variables or files. Keep image transfers local and never push images or dump full inspect results in chat.
- Preserve existing security properties, including socket mounts and privileged settings, but do not grant new privileges, mount new host folders, or start containers during migration. Seek the user's decision before a requested expansion of access.
- Bind-backed volumes point to existing directories. Copy the volume definition only for a confirmed same-host Mac path. Never recursively copy, change permissions on, or otherwise inspect that directory merely to migrate the definition.
- Correctly distinguish persistent volume data, writable container files, read-only image layers, source bind mounts, configuration, and build cache. Snapshots change image IDs and recreated containers get new IDs. Running process memory, historical logs, timestamp history, previously assigned dynamic network addresses, and Docker build cache are outside the ordinary migration; explain any requested exceptions.
- Keep the source quiescent throughout the migration, including avoiding edits to stopped containers. Do not blindly rerun a native migration with `--force`, delete unknown volumes, or overwrite a nonempty destination. Resume by verifying completed objects and copying only the remaining ones.
