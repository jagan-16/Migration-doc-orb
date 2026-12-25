# Docker to OrbStack

**An Agent Skill and a local Python migration utility for macOS.**

Migrate Docker Desktop containers to OrbStack while retaining their existing data, locally cached images, volume definitions, and configuration. Keep Docker Desktop as a recovery copy until you have verified the migrated applications.

> **Experimental preview:** The underlying recovery approach was used to recover a real partial migration. The generalized utility has offline automated tests, but has not yet been validated end-to-end across live Docker Desktop and OrbStack versions. Test on non-critical workloads first and retain your own backups.

## Why this exists

OrbStack has a built-in Docker Desktop migration. In a real-world migration, it created some containers but skipped their writable files because of an unsupported graph driver. It also attempted to pull local-only images, left destination volumes empty, and fetched newer versions of some images. The recovery used local container snapshots, volume archives, and the Docker Engine API.

This skill documents that workflow and provides a reusable utility for the common local-engine case. See [the migration runbook](references/migration.md) for the native migration option, troubleshooting, and recovery details.

## What it handles

| Resource | Approach |
| --- | --- |
| Stopped and running containers | Gracefully stop authorized workloads, snapshot their existing files, and recreate stopped containers |
| Writable container files | Commit to locally stored images and verify snapshot image IDs |
| Ordinary Docker volumes | Stream GNU tar archives over the local Docker CLI and compare SHA-256 checksums |
| Local Mac bind-backed volumes | Recreate the same mount definitions without copying or modifying host directories |
| User-defined bridge networks | Restore compatible network configurations and aliases |
| Original tagged images | Copy exact locally cached images and retry individual platforms when export fails |

The migration utility requires two distinct local Unix-socket Docker engines. It does not migrate live process memory, historical container logs, build cache, or untagged images. Recreated containers receive new IDs, and their writable changes live in the snapshot image. Dynamic network addresses can change. Storage plugins, shared container namespaces, device mappings, and certain custom networks need separate handling.

## Requirements

- macOS with Docker Desktop and OrbStack installed and running
- The Docker CLI, with access to both contexts (default names are `desktop-linux` and `orbstack`)
- Python 3.10 or later
- An **already local, trusted** image containing GNU tar, such as `postgres:16` if you already have it
- Sufficient free disk space for copied images and data
- A maintenance window to stop source workloads

The utility uses only the Python standard library. It never downloads a helper image automatically.

## Install as an Agent Skill

Clone the repository into a personal skill directory used by your agent.

```bash
git clone https://github.com/jagan-16/Migration-doc-orb.git ~/.codex/skills/docker-to-orbstack
```

Ask Codex to use the skill:

```text
$docker-to-orbstack Migrate my Docker Desktop containers and volumes to OrbStack.
```

For agents using the Agent Skills convention, place the repository in one of the agent's supported skill directories. The entrypoint is [SKILL.md](SKILL.md).

## Use directly from the terminal

```bash
git clone https://github.com/jagan-16/Migration-doc-orb.git docker-to-orbstack
cd docker-to-orbstack
python3 scripts/migrate.py plan
```

The plan is read-only. Review the source containers, destination conflicts, storage types, and downtime. When ready:

```bash
python3 scripts/migrate.py apply --helper-image postgres:16
```

Substitute an available local GNU tar image if necessary. The apply command stops source containers gracefully, copies data, recreates destination containers, and performs verification while they remain stopped. An exit code of 2 means the workload copy was verified during apply but one or more original image tags could not be imported. An exit code of 1 means the migration stopped at an error.

```bash
python3 scripts/migrate.py verify --helper-image postgres:16
```

If only original image tags need recovery, retry the image stage without modifying containers or volumes:

```bash
python3 scripts/migrate.py images
```

Use `--source` and `--target` to specify alternative local context names.

### Recover a partial native migration

Run the plan, identify the empty placeholders created by the failed attempt, and pass their exact names only after reviewing them. Example:

```bash
python3 scripts/migrate.py apply --helper-image postgres:16 \
  --replace-placeholder database \
  --replace-empty-volume app_db_data
```

The utility checks that a named container is in the created state and has an empty writable layer before removing it. It retains volumes when removing containers and refuses to overwrite nonempty volumes with different contents. Existing unrecognized destination containers or incompatible storage definitions require review. If a prior migration pulled a different version of the same image tag, authorize that specific replacement with `--replace-image-tag TAG` during the apply or images stage.

### Cut over and test

After successful verification, switch the active context, start the required containers individually, and test your applications.

```bash
docker context use orbstack
docker ps -a
docker volume ls
docker start <container-name>
```

Do not start both engines' databases against the same bind-mounted directory. The utility does not automatically change the active context, start restored applications, uninstall Docker Desktop, or delete source data.

## Security and safety

- Local snapshot images can contain secrets from container files and environment variables. Keep them private; do not push them to registries.
- The utility does not use `sudo`, modify socket permissions, expose a TCP Docker API, pull images, or mount new host folders.
- Helpers have no network access and source volumes are mounted read-only.
- Existing container permissions, published ports, and bind mounts must be reviewed before startup. Preserve and understand any pre-existing Docker socket mounts.
- Use a trusted local utility image. The migration is not an atomic transaction and does not replace a proper backup.
- Special configurations or mismatched content cause the utility to stop. Keep both engines intact and diagnose the reported conflict.

## Development and tests

```bash
python3 -m unittest discover -s tests -v
```

Tests use synthetic Docker metadata and mocked transfers. They do not contact Docker or OrbStack and do not require containers to run in CI.

When reporting a problem, include sanitized command output, your Docker and OrbStack versions, and the stage that failed. Do not include raw container inspect JSON, credentials, database archives, or private host paths.

This is an independent community project. It is not affiliated with Docker or OrbStack.
