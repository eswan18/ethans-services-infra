# ethans-services-infra

Infrastructure as code for Ethan's services, using Pulumi with Python on GCP.

## What's Managed

- **GKE Cluster** (`main-cluster` in `us-central1-a`)
  - Spot pool (`e2-medium`) for cost-efficient workloads
  - On-demand pool (`e2-standard-2`) for reliable workloads
  - Workload Identity enabled

- **Artifact Registry** for container images: one repository, `containers`,
  shared by every service. Its clean-up policies delete any version older
  than 3 days, except every tagged image younger than 30 days, the current
  `buildcache*` caches and each package's 20 most recent versions (the
  comment above the repository in `__main__.py` says why each). Each
  deletion is logged as a `BatchDeleteVersions` in the Data Access audit
  log, which is on for Artifact Registry's writes for that reason. Read a
  day's worth with

  ```bash
  gcloud logging read 'protoPayload.methodName="google.devtools.artifactregistry.v1.ArtifactRegistry.BatchDeleteVersions"' --freshness=2d --format=json
  ```

  Before changing a policy, set `cleanup_policy_dry_run=True` for a day:
  the entries are then logged with `validateOnly=true` and nothing is
  deleted.

  A deleted image is gone: rolling back past what the policies keep means
  rebuilding from the commit.

- **Service Accounts** with Workload Identity bindings
  - `fitness-api-staging-sa` / `fitness-api-prod-sa`
  - `fitness-api-staging-migrate-sa` / `fitness-api-prod-migrate-sa`
    (footstrike-api's migrate Job; the only readers of
    `footstrike_api_{env}_migrate_database_url`)
  - `identity-staging-sa` / `identity-prod-sa`
  - `argocd-image-updater-sa`

- **Secret Manager** secrets for each service/environment

- **Cloud Build Triggers** for CI/CD: one `{service}-build` per service pushing to
  `main` (asset-manager, bifrost, comms, footstrike-api, footstrike-dashboard,
  forecasting, gray, identity), plus a manual `{service}-preview-build` for each
  service onboarded to preview environments, which bifrost invokes to build a
  branch.
  Preview triggers are named after the **bifrost registry key**, not the repo —
  the two differ for asset-manager (`asset_manager`), and a trigger named after
  the repo is one bifrost would never find.
  Both of gray's triggers are **2nd gen**: they live in `us-central1`, not
  `global`, and build from the `gray` repository under the `github-eswan18`
  connection. The connection was made by hand in the console; Pulumi refers to
  it by name and neither defines nor imports it. Every other service is still
  on 1st-gen global triggers.

- **Secret Manager CSI stack** — how pods get their secrets
  - `secrets-store-csi-driver` (upstream Helm chart)
  - `secrets-store-csi-driver-provider-gcp` (vendored manifest, see below)

  Every service's `SecretProviderClass` goes through both. If the provider is
  down, pods that are already running keep their mounted secrets, but any pod
  that *starts* will fail to mount until it is back.


- **cloudflared** — the Cloudflare Tunnel connector (Deployment + namespace +
  token secret) that carries every prod public hostname. The tunnel itself and
  its hostname routing stay in the Cloudflare Zero Trust dashboard; only the
  in-cluster connector is managed here. The live routing is transcribed in
  [`docs/cloudflare-tunnel.md`](docs/cloudflare-tunnel.md), which is the
  recovery input after a rebuild — and is regenerated from the cluster, not
  the dashboard.


- **Cloud Storage bucket** — `gray-backups-prod`, Gray production's nightly
  database dumps, which a lifecycle rule deletes after 90 days; an unlocked
  30-day retention policy stops anyone deleting one sooner. Its writer,
  `gray-prod-migrate-sa`, may only create objects in it, and only the
  project's owners can read them: its IAM policy is authoritative. It is
  `protect`ed and `retain_on_delete`.

- **Gray image buckets** — `ethans-services-gray-images-prod` and
  `ethans-services-gray-images-staging` in `us-central1`. Each bucket
  blocks public access and grants its Gray application service account
  the custom `grayImageObjects` role only there. The app can create,
  read and delete objects by name. Project owners retain recovery access.
  Both buckets have deletion protection and retain their data on removal.
  Soft delete keeps production images recoverable for 90 days to match
  database backups and staging images for 7 days. Set Gray's `IMAGE_BUCKET`
  from the corresponding `gray_images_prod_bucket` or
  `gray_images_staging_bucket` stack output after applying this stack.

- **Cloudflare R2 buckets** — `footstrike-raw-prod` and
  `footstrike-raw-staging`, footstrike-api's raw workout archive (heart-rate
  samples and GPS routes; the only copy). Both are `protect`ed and
  `retain_on_delete`, and each has its public `r2.dev` URL pinned off. Needs
  the `cloudflare-r2-api-token` stack secret (Account > Workers R2 Storage >
  Edit). The R2 **access keys**, lifecycle rules and custom domains are still
  managed by hand in the Cloudflare dashboard.

- **Monitoring** — uptime checks against each prod health endpoint, the email
  notification channel, and the four alert policies (`Pod Crash Loop`,
  `Prod Uptime Check Failure`, `Comms Dead Letters`, and `Gray Prod Errors`,
  which matches ERROR lines in Gray production's logs).

- **Pub/Sub dead letters** — every comms subscription backs off on a nack
  (10s doubling to 10min) and, after 15 attempts, moves the message to
  `comms-dead-letters-{env}`, which keeps it on `comms-dead-letters-{env}-sub`
  for 14 days. Read them with
  `gcloud pubsub subscriptions pull comms-dead-letters-prod-sub --limit=10`
  (add `--auto-ack` to clear them). Prod alerts by email when any arrive.

- **ArgoCD bootstrap secrets** (namespace `argocd`) — `gar-pull-secret` for
  Artifact Registry (Pulumi mints the service-account key itself, so there is
  nothing to hand-carry) and `github-eswan18-repocreds`, the credential
  template for the private `eswan18` repos. The latter's PAT **expires**;
  renew with `pulumi config set --secret github-repocreds-pat` + `pulumi up`.


## Prerequisites

- `gcloud` authenticated with access to the `ethans-services` project
- `pulumi` CLI logged in
- `uv` for Python dependency management

## Usage

```bash
# Preview changes
pulumi preview

# Deploy changes
pulumi up
```

## Bumping the Secret Manager CSI provider

Google publishes no Helm chart for the GCP provider plugin, so
`k8s/secrets-store-csi-driver-provider-gcp.yaml` is upstream's
`deploy/provider-gcp-plugin.yaml` vendored **verbatim** — no local edits, which
is what keeps a bump to a one-line diff:

```bash
TAG=v1.19.0   # whatever is newest
curl -sSf -o k8s/secrets-store-csi-driver-provider-gcp.yaml \
  "https://raw.githubusercontent.com/GoogleCloudPlatform/secrets-store-csi-driver-provider-gcp/$TAG/deploy/provider-gcp-plugin.yaml"
git diff      # expect the image digest to change, and nothing else
pulumi up
```

Upstream pins the image by digest, so that digest line *is* the version. Check
the [changelog][csi-changelog] first; everything through v1.19.0 has been Go and
dependency bumps with no breaking changes.

**Don't let this drift.** Google deprecates old plugin images in Artifact
Registry by retagging them `deprecated-public-image-*`, and eventually removes
them. Because the DaemonSet uses `imagePullPolicy: IfNotPresent`, a pulled image
keeps working on a node that already cached it and fails only when a *new* node
tries to pull it — so the failure surfaces at node replacement, taking down
secret mounting for every service at the least convenient moment. GCP emails an
advisory when a version goes deprecated.

[csi-changelog]: https://github.com/GoogleCloudPlatform/secrets-store-csi-driver-provider-gcp/blob/main/CHANGELOG.md


## Deployment Helper

**The deploy CLI has moved to the bifrost repo.** `ib.py` (and its companion
check script `verify_preview_progress.py`) used to live here; they were ported
to Go as `cmd/bif` in bifrost and deleted from this repo. Install it from a
bifrost checkout:

```bash
cd ../bifrost && make install   # go install ./cmd/bif
```

Then `bif status`, `bif promote` and `bif preview` do what `ib status`,
`ib promote` and `ib preview` did. See bifrost's `README.md` for the full
command list, the exit-code contract, and the two places `bif` deliberately
behaves differently from the Python it replaced.

`bif status` and `bif promote` still work when bifrost itself is down — they
talk to the cluster directly through client-go, never to bifrost's API, which
is what makes `bif promote bifrost` the recovery path for bifrost. (`bif
preview` is an HTTP client of bifrost's API, as `ib preview` was.)

### The `SERVICES` list is no longer maintained here

`ib.py` carried a hardcoded `SERVICES` list that duplicated bifrost's service
registry on purpose: the CLI had to keep working with bifrost down, so it could
not fetch the list over the network. `bif` reads bifrost's
`internal/registry/registry.yaml`, which is `//go:embed`ed into the binary —
compiled in, not fetched — so the offline property survives without the
duplicate. **Adding a service to the fleet no longer requires an edit in this
repo.** Add the registry entry in bifrost; see its
`docs/adding-a-service.md`.
