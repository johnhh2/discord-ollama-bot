# Deploying from published images

The [quick start](../README.md#quick-start-docker) builds the bot from source. CI also publishes images to GHCR, and you can run those instead.

## Running the published images

Add the second Compose file (Docker Compose 2.24.4 or newer):

```bash
docker compose -f docker-compose.yml -f docker-compose.images.yml up -d
```

`:latest` is the newest release, so there must be at least one. Set `IMAGE_TAG` (for example `v1.2.0` or `sha-abc1234`) to pin or roll back. Rolling back the image doesn't undo database migrations.

## Auto-updating with Portainer

On a stack deployed from this Git repository:

1. Add `docker-compose.images.yml` as an additional compose path.
2. Set the repository reference to `refs/heads/deploy`.
3. Turn on GitOps updates with polling.

If the GHCR packages are private, make them public or add a GHCR login under Portainer's registries. To go back to building from source, undo steps 1 and 2.

## Releasing

Every push to `main` that passes CI publishes the scanned images as `sha-<commit>`. To release, push the commit to `main`, then tag it:

```bash
git tag v1.0.0
git push origin v1.0.0
```

The tag adds the version and `:latest` tags, then moves the `deploy` branch that Portainer polls.

```mermaid
flowchart LR
    C[push to main] --> CI[GitHub Actions<br/>7 CI gates] --> R[(GHCR images<br/>sha-commit)]
    T[push v* tag] --> CI
    R -->|v* tag only| L[version + latest tags] --> D[deploy branch moves] --> N[Portainer polls it<br/>pulls and restarts]
```
