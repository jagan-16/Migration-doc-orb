# Changelog

## 0.1.0-preview

Initial experimental preview.

- Agent Skill with a local, documented migration workflow.
- Standard-library Python tool with read-only planning, snapshot-based migration, integrity verification, and image-only retries.
- Named and anonymous local-volume preservation, with reviewed bind-backed volume definitions.
- Recovery guidance for skipped writable layers, empty destination volumes, local-only images, and multi-platform export failures.
- Explicit safeguards for destination conflicts, new host directory creation, and preservation of Docker Desktop originals.
- Offline unit tests and GitHub Actions workflow. Live cross-engine integration tests remain outstanding.
