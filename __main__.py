"""Infrastructure for Ethan's Services in GCP"""

import base64
import json

import pulumi
import pulumi_cloudflare as cloudflare
import pulumi_kubernetes as k8s
from pulumi_gcp import (
    artifactregistry,
    cloudbuild,
    cloudbuildv2,
    container,
    monitoring,
    organizations,
    projects,
    pubsub,
    secretmanager,
    serviceaccount,
    storage,
)

# Configuration
config = pulumi.Config()
project = "ethans-services"
region = "us-central1"
zone = "us-central1-a"
github_owner = "eswan18"
# The Footstrike repos live in their own GitHub org (moved Oct 2026); everything else
# stays under github_owner.
footstrike_github_owner = "Footstrike"
project_number = "754418346661"
cloud_build_sa = f"projects/{project}/serviceAccounts/{project_number}-compute@developer.gserviceaccount.com"

# Artifact Registry repository
#
# Every service's images share it: main builds tagged with their commit's short
# SHA (footstrike-dashboard's as <sha>-prod and <sha>-staging), preview builds
# tagged preview-<sha>, and each service's BuildKit registry cache, tagged
# buildcache (footstrike-dashboard: buildcache-prod and buildcache-staging).
# Production runs the same SHA-tagged image staging ran (bif promote copies the
# tag), so no tag tells a deployed image from one that never was.
#
# The clean-up policies delete any version older than 3 days unless a keep
# policy matches it; a keep policy always wins over a delete policy. Kept:
#   - every tagged image younger than 30 days: every commit build, so the
#     running image and the one before it, to roll back to, survive however
#     many builds follow them; and every preview image, which bifrost reuses
#     for as long as its preview lives;
#   - the current build caches, however old;
#   - each package's 20 most recent versions, however old, so that a service
#     not built for over 30 days keeps its last builds, the running one among
#     them. A running image older than 30 days with 20 newer versions above it
#     is not kept: about 5 builds, since a buildx build pushes an index, its
#     image, an attestation and a cache manifest.
# What goes: untagged versions (superseded cache manifests, which hold most of
# the bytes, and the manifests of deleted indexes), previews and builds older
# than 30 days beyond their package's latest 20. Artifact Registry never
# deletes a manifest that a kept index refers to, so a kept image keeps its
# platform manifest and attestation. The policies run about once a day.
container_registry = artifactregistry.Repository(
    "containers",
    description="Container images",
    format="DOCKER",
    location=region,
    project=project,
    repository_id="containers",
    # The policies delete. Each deletion is logged (BatchDeleteVersions, in
    # the Data Access audit log that artifact_registry_data_write_logs turns
    # on). To see what a change to them would delete before it does, set this
    # to True for a day: the same entries are then logged with
    # validateOnly=true and nothing is deleted.
    cleanup_policy_dry_run=False,
    cleanup_policies=[
        artifactregistry.RepositoryCleanupPolicyArgs(
            id="delete-after-3-days",
            action="DELETE",
            condition=artifactregistry.RepositoryCleanupPolicyConditionArgs(
                tag_state="ANY",
                older_than="259200s",  # 3 days
            ),
        ),
        artifactregistry.RepositoryCleanupPolicyArgs(
            id="keep-tagged-30-days",
            action="KEEP",
            condition=artifactregistry.RepositoryCleanupPolicyConditionArgs(
                tag_state="TAGGED",
                newer_than="2592000s",  # 30 days
            ),
        ),
        artifactregistry.RepositoryCleanupPolicyArgs(
            id="keep-build-caches",
            action="KEEP",
            condition=artifactregistry.RepositoryCleanupPolicyConditionArgs(
                tag_state="TAGGED",
                tag_prefixes=["buildcache"],
            ),
        ),
        artifactregistry.RepositoryCleanupPolicyArgs(
            id="keep-latest-20",
            action="KEEP",
            most_recent_versions=artifactregistry.RepositoryCleanupPolicyMostRecentVersionsArgs(
                keep_count=20,
            ),
        ),
    ],
    opts=pulumi.ResourceOptions(protect=True),
)

# Artifact Registry's Data Access audit logs of writes: pushes, deletions, and
# the clean-up policies' deletions, a dry run's included, which are logged
# nowhere else.
artifact_registry_data_write_logs = projects.IAMAuditConfig(
    "artifact-registry-data-write-logs",
    project=project,
    service="artifactregistry.googleapis.com",
    audit_log_configs=[
        projects.IAMAuditConfigAuditLogConfigArgs(log_type="DATA_WRITE"),
    ],
)

# GKE Cluster
main_cluster = container.Cluster(
    "main-cluster",
    addons_config={
        "gce_persistent_disk_csi_driver_config": {
            "enabled": True,
        },
        "network_policy_config": {
            "disabled": True,
        },
    },
    anonymous_authentication_config={
        "mode": "ENABLED",
    },
    cluster_ipv4_cidr="10.36.0.0/14",
    cluster_telemetry={
        "type": "ENABLED",
    },
    control_plane_endpoints_config={
        "dns_endpoint_config": {
            "endpoint": "gke-3fd139f806604cd19549a21e2dd49874e01e-754418346661.us-central1-a.gke.goog",
        },
        "ip_endpoints_config": {
            "enabled": True,
        },
    },
    database_encryption={
        "state": "DECRYPTED",
    },
    default_max_pods_per_node=110,
    location=zone,
    logging_config={
        "enable_components": [
            "SYSTEM_COMPONENTS",
            "WORKLOADS",
        ],
    },
    # Confine GKE auto-upgrades (node + control plane) to 08:00-12:00 UTC,
    # i.e. 3-7am Chicago: single-node cluster, so upgrades mean brief downtime.
    maintenance_policy={
        "daily_maintenance_window": {
            "start_time": "08:00",
        },
    },
    master_auth={
        "client_certificate_config": {
            "issue_client_certificate": False,
        },
    },
    monitoring_config={
        "advanced_datapath_observability_config": {
            "enable_metrics": False,
            "enable_relay": False,
        },
        # CADVISOR/KUBELET + managed Prometheus were GKE creation defaults:
        # ~$22/mo of samples with no dashboards or alerts reading them. Free
        # SYSTEM_COMPONENTS metrics (kubernetes.io/*) cover the crash-loop alert.
        "enable_components": [
            "SYSTEM_COMPONENTS",
        ],
        "managed_prometheus": {
            "enabled": False,
        },
    },
    name="main-cluster",
    network=f"projects/{project}/global/networks/default",
    network_policy={
        "enabled": False,
        "provider": "PROVIDER_UNSPECIFIED",
    },
    networking_mode="VPC_NATIVE",
    node_config={
        "boot_disk": {
            "disk_type": "pd-balanced",
            "size_gb": 100,
        },
        "disk_size_gb": 100,
        "disk_type": "pd-balanced",
        "image_type": "COS_CONTAINERD",
        "kubelet_config": {
            "insecure_kubelet_readonly_port_enabled": "FALSE",
            "max_parallel_image_pulls": 2,
        },
        "logging_variant": "DEFAULT",
        "machine_type": "e2-standard-2",
        "metadata": {
            "disable-legacy-endpoints": "true",
        },
        "oauth_scopes": [
            "https://www.googleapis.com/auth/devstorage.read_only",
            "https://www.googleapis.com/auth/logging.write",
            "https://www.googleapis.com/auth/monitoring",
            "https://www.googleapis.com/auth/service.management.readonly",
            "https://www.googleapis.com/auth/servicecontrol",
            "https://www.googleapis.com/auth/trace.append",
        ],
        "resource_labels": {
            "goog-gke-node-pool-provisioning-model": "on-demand",
        },
        "service_account": "default",
        "workload_metadata_config": {
            "mode": "GKE_METADATA",
        },
    },
    node_pool_auto_config={
        "node_kubelet_config": {
            "insecure_kubelet_readonly_port_enabled": "FALSE",
        },
    },
    node_pool_defaults={
        "node_config_defaults": {
            "insecure_kubelet_readonly_port_enabled": "FALSE",
            "logging_variant": "DEFAULT",
        },
    },
    node_pools=[
        {
            "initial_node_count": 1,
            "max_pods_per_node": 110,
            "name": "default-pool-std2",
            "network_config": {
                "pod_ipv4_cidr_block": "10.36.0.0/14",
                "pod_range": "gke-main-cluster-pods-3fd139f8",
            },
            "node_config": {
                "boot_disk": {
                    "disk_type": "pd-balanced",
                    "size_gb": 100,
                },
                "disk_size_gb": 100,
                "disk_type": "pd-balanced",
                "image_type": "COS_CONTAINERD",
                "kubelet_config": {
                    "insecure_kubelet_readonly_port_enabled": "FALSE",
                    "max_parallel_image_pulls": 2,
                },
                "logging_variant": "DEFAULT",
                "machine_type": "e2-standard-2",
                "metadata": {
                    "disable-legacy-endpoints": "true",
                },
                "oauth_scopes": [
                    "https://www.googleapis.com/auth/devstorage.read_only",
                    "https://www.googleapis.com/auth/logging.write",
                    "https://www.googleapis.com/auth/monitoring",
                    "https://www.googleapis.com/auth/service.management.readonly",
                    "https://www.googleapis.com/auth/servicecontrol",
                    "https://www.googleapis.com/auth/trace.append",
                ],
                "resource_labels": {
                    "goog-gke-node-pool-provisioning-model": "on-demand",
                },
                "service_account": "default",
                "workload_metadata_config": {
                    "mode": "GKE_METADATA",
                },
            },
            "node_count": 1,
            "node_locations": [zone],
            "upgrade_settings": {
                "max_surge": 1,
            },
        },
    ],
    notification_config={
        "pubsub": {
            "enabled": False,
        },
    },
    pod_autoscaling={
        "hpa_profile": "PERFORMANCE",
    },
    pod_security_policy_config={
        "enabled": False,
    },
    private_cluster_config={
        "master_global_access_config": {
            "enabled": False,
        },
    },
    project=project,
    protect_config={
        "workload_config": {
            "audit_mode": "BASIC",
        },
        "workload_vulnerability_mode": "WORKLOAD_VULNERABILITY_MODE_UNSPECIFIED",
    },
    rbac_binding_config={
        "enable_insecure_binding_system_authenticated": True,
        "enable_insecure_binding_system_unauthenticated": True,
    },
    release_channel={
        "channel": "REGULAR",
    },
    secret_manager_config={
        "enabled": False,
    },
    secret_sync_config={
        "enabled": False,
    },
    security_posture_config={
        "mode": "BASIC",
        "vulnerability_mode": "VULNERABILITY_MODE_UNSPECIFIED",
    },
    service_external_ips_config={
        "enabled": False,
    },
    subnetwork=f"projects/{project}/regions/{region}/subnetworks/default",
    workload_identity_config={
        "workload_pool": f"{project}.svc.id.goog",
    },
    opts=pulumi.ResourceOptions(protect=True),
)


# K8s Provider (uses existing kubeconfig context)
k8s_provider = k8s.Provider(
    "gke-k8s",
    context="gke_ethans-services_us-central1-a_main-cluster",
)

# Service Accounts
identity_staging_sa = serviceaccount.Account(
    "identity-staging-sa",
    account_id="identity-staging-sa",
    display_name="Identity Staging Service Account",
    project=project,
)
identity_prod_sa = serviceaccount.Account(
    "identity-prod-sa",
    account_id="identity-prod-sa",
    display_name="Identity Prod Service Account",
    project=project,
)
fitness_api_staging_sa = serviceaccount.Account(
    "fitness-api-staging-sa",
    account_id="fitness-api-staging-sa",
    display_name="Fitness API Staging",
    project=project,
)
fitness_api_prod_sa = serviceaccount.Account(
    "fitness-api-prod-sa",
    account_id="fitness-api-prod-sa",
    display_name="Fitness API Prod",
    project=project,
)
# footstrike-api's migrate Job runs as these, not as the app's accounts above:
# only they can read the database owner's connection string. Named
# fitness-api-* like the app's accounts, and because
# "footstrike-api-staging-migrate-sa" is over the 30-character limit on an
# account id.
fitness_api_staging_migrate_sa = serviceaccount.Account(
    "fitness-api-staging-migrate-sa",
    account_id="fitness-api-staging-migrate-sa",
    display_name="Footstrike API Staging Migrate",
    project=project,
)
fitness_api_prod_migrate_sa = serviceaccount.Account(
    "fitness-api-prod-migrate-sa",
    account_id="fitness-api-prod-migrate-sa",
    display_name="Footstrike API Prod Migrate",
    project=project,
)
# This service was asset-manager until Oct 2026. Like forecasting -> haruspex,
# the rename could not happen in place (service accounts, secrets and
# namespaces have no rename), so the sensibility identity was built alongside,
# traffic was cut over, and the asset-manager-* resources were deleted.
sensibility_staging_sa = serviceaccount.Account(
    "sensibility-staging-sa",
    account_id="sensibility-staging-sa",
    display_name="Sensibility Staging Service Account",
    project=project,
)
sensibility_prod_sa = serviceaccount.Account(
    "sensibility-prod-sa",
    account_id="sensibility-prod-sa",
    display_name="Sensibility Prod Service Account",
    project=project,
)
# This service is named haruspex everywhere now. It was `forecasting` until
# Sept 2026; the rename could not happen in place because service accounts,
# secrets and namespaces have no rename operation, so the haruspex identity was
# built alongside the old one, traffic was cut over, and the forecasting-*
# resources were then deleted. Only forecasting_sentry_auth_token survives, and
# only because Cloud Build reads it by name.
haruspex_staging_sa = serviceaccount.Account(
    "haruspex-staging-sa",
    account_id="haruspex-staging-sa",
    display_name="Haruspex Staging Service Account",
    project=project,
)
haruspex_prod_sa = serviceaccount.Account(
    "haruspex-prod-sa",
    account_id="haruspex-prod-sa",
    display_name="Haruspex Prod Service Account",
    project=project,
)
comms_staging_sa = serviceaccount.Account(
    "comms-staging-sa",
    account_id="comms-staging-sa",
    display_name="Comms Staging Service Account",
    project=project,
)
comms_prod_sa = serviceaccount.Account(
    "comms-prod-sa",
    account_id="comms-prod-sa",
    display_name="Comms Prod Service Account",
    project=project,
)
bifrost_staging_sa = serviceaccount.Account(
    "bifrost-staging-sa",
    account_id="bifrost-staging-sa",
    display_name="Bifrost Staging Service Account",
    project=project,
)
bifrost_prod_sa = serviceaccount.Account(
    "bifrost-prod-sa",
    account_id="bifrost-prod-sa",
    display_name="Bifrost Prod Service Account",
    project=project,
)
gray_staging_sa = serviceaccount.Account(
    "gray-staging-sa",
    account_id="gray-staging-sa",
    display_name="Gray Staging Service Account",
    project=project,
)
gray_prod_sa = serviceaccount.Account(
    "gray-prod-sa",
    account_id="gray-prod-sa",
    display_name="Gray Prod Service Account",
    project=project,
)
gray_staging_migrate_sa = serviceaccount.Account(
    "gray-staging-migrate-sa",
    account_id="gray-staging-migrate-sa",
    display_name="Gray Staging Migrate Service Account",
    project=project,
)
gray_prod_migrate_sa = serviceaccount.Account(
    "gray-prod-migrate-sa",
    account_id="gray-prod-migrate-sa",
    display_name="Gray Prod Migrate Service Account",
    project=project,
)
argocd_image_updater_sa = serviceaccount.Account(
    "argocd-image-updater-sa",
    account_id="argocd-image-updater-sa",
    display_name="ArgoCD Image Updater",
    project=project,
)

# Workload Identity bindings
# (The GCP SAs keep their fitness-api-* names from before the Footstrike
# rename; only the namespace/KSA side was renamed.)
footstrike_api_prod_wi = serviceaccount.IAMMember(
    "footstrike-api-prod-workload-identity",
    service_account_id=fitness_api_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[footstrike-api-prod/footstrike-api-prod-ksa]",
)
footstrike_api_staging_wi = serviceaccount.IAMMember(
    "footstrike-api-staging-workload-identity",
    service_account_id=fitness_api_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[footstrike-api-staging/footstrike-api-staging-ksa]",
)
footstrike_api_prod_migrate_wi = serviceaccount.IAMMember(
    "footstrike-api-prod-migrate-workload-identity",
    service_account_id=fitness_api_prod_migrate_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[footstrike-api-prod/footstrike-api-prod-migrate-ksa]",
)
footstrike_api_staging_migrate_wi = serviceaccount.IAMMember(
    "footstrike-api-staging-migrate-workload-identity",
    service_account_id=fitness_api_staging_migrate_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[footstrike-api-staging/footstrike-api-staging-migrate-ksa]",
)
identity_prod_wi = serviceaccount.IAMMember(
    "identity-prod-workload-identity",
    service_account_id=identity_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[identity-prod/identity-prod-ksa]",
)
identity_staging_wi = serviceaccount.IAMMember(
    "identity-staging-workload-identity",
    service_account_id=identity_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[identity-staging/identity-staging-ksa]",
)
sensibility_prod_wi = serviceaccount.IAMMember(
    "sensibility-prod-workload-identity",
    service_account_id=sensibility_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[sensibility-prod/sensibility-prod-ksa]",
)
sensibility_staging_wi = serviceaccount.IAMMember(
    "sensibility-staging-workload-identity",
    service_account_id=sensibility_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[sensibility-staging/sensibility-staging-ksa]",
)
haruspex_prod_wi = serviceaccount.IAMMember(
    "haruspex-prod-workload-identity",
    service_account_id=haruspex_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[haruspex-prod/haruspex-prod-ksa]",
)
haruspex_staging_wi = serviceaccount.IAMMember(
    "haruspex-staging-workload-identity",
    service_account_id=haruspex_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[haruspex-staging/haruspex-staging-ksa]",
)
comms_prod_wi = serviceaccount.IAMMember(
    "comms-prod-workload-identity",
    service_account_id=comms_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[comms-prod/comms-prod-ksa]",
)
comms_staging_wi = serviceaccount.IAMMember(
    "comms-staging-workload-identity",
    service_account_id=comms_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[comms-staging/comms-staging-ksa]",
)
bifrost_prod_wi = serviceaccount.IAMMember(
    "bifrost-prod-workload-identity",
    service_account_id=bifrost_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[bifrost-prod/bifrost-prod-ksa]",
)
bifrost_staging_wi = serviceaccount.IAMMember(
    "bifrost-staging-workload-identity",
    service_account_id=bifrost_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[bifrost-staging/bifrost-staging-ksa]",
)
gray_prod_wi = serviceaccount.IAMMember(
    "gray-prod-workload-identity",
    service_account_id=gray_prod_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[gray-prod/gray-prod-ksa]",
)
gray_staging_wi = serviceaccount.IAMMember(
    "gray-staging-workload-identity",
    service_account_id=gray_staging_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[gray-staging/gray-staging-ksa]",
)
gray_prod_migrate_wi = serviceaccount.IAMMember(
    "gray-prod-migrate-workload-identity",
    service_account_id=gray_prod_migrate_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[gray-prod/gray-prod-migrate-ksa]",
)
gray_staging_migrate_wi = serviceaccount.IAMMember(
    "gray-staging-migrate-workload-identity",
    service_account_id=gray_staging_migrate_sa.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{project}.svc.id.goog[gray-staging/gray-staging-migrate-ksa]",
)

# Secret Manager access (per-secret IAM bindings)
# Maps each service account to the secrets it needs access to.
#
# Both the dict keys here and the strings in secret_names below are Pulumi
# RESOURCE-NAME ANCHORS, not labels — renaming one is a destroy-and-recreate,
# not an edit:
#
#   - A key here feeds `f"{env_key}-access-{secret_name}"`, so renaming it
#     replaces that service account's IAM bindings. Recoverable, but it briefly
#     revokes the running app's access to its own secrets.
#   - A string in secret_names is passed as both the Pulumi resource name and
#     the secret_id, so renaming it DESTROYS the secret and every version in
#     it. Secret Manager has no undelete.
#
# The Aug 2026 fitness_api_* -> footstrike_api_* rename is the worked example:
# it could not be done by editing these strings. It took five phases — create
# the new secrets alongside the old, copy each value with a digest check,
# repoint the SecretProviderClasses, soak, and only then delete the originals.
# The keys below still read `fitness-api-*` because the service accounts really
# are named `fitness-api-{env}-sa`; that one is a deliberate keep, not a
# leftover.
secret_access = {
    "fitness-api-prod": (
        fitness_api_prod_sa,
        [
            "footstrike_api_prod_database_url",
            "footstrike_api_prod_google_client_id",
            "footstrike_api_prod_google_client_secret",
            "footstrike_api_prod_oauth_state_secret",
            "footstrike_api_prod_r2_access_key_id",
            "footstrike_api_prod_r2_secret_access_key",
            "footstrike_api_prod_credential_encryption_key",
        ],
    ),
    "fitness-api-staging": (
        fitness_api_staging_sa,
        [
            "footstrike_api_staging_database_url",
            "footstrike_api_staging_google_client_id",
            "footstrike_api_staging_google_client_secret",
            "footstrike_api_staging_oauth_state_secret",
            "footstrike_api_staging_r2_access_key_id",
            "footstrike_api_staging_r2_secret_access_key",
            "footstrike_api_staging_credential_encryption_key",
        ],
    ),
    "fitness-api-prod-migrate": (
        fitness_api_prod_migrate_sa,
        [
            "footstrike_api_prod_migrate_database_url",
        ],
    ),
    "fitness-api-staging-migrate": (
        fitness_api_staging_migrate_sa,
        [
            "footstrike_api_staging_migrate_database_url",
        ],
    ),
    "identity-prod": (
        identity_prod_sa,
        [
            "identity_prod_database_url",
            "identity_prod_jwt_private_key",
            "identity_prod_resend_api_key",
            "identity_prod_storage_access_key",
            "identity_prod_storage_secret_key",
            "identity_prod_storage_token",
        ],
    ),
    "identity-staging": (
        identity_staging_sa,
        [
            "identity_staging_database_url",
            "identity_staging_jwt_private_key",
            "identity_staging_resend_api_key",
            "identity_staging_storage_access_key",
            "identity_staging_storage_secret_key",
            "identity_staging_storage_token",
        ],
    ),
    "sensibility-prod": (
        sensibility_prod_sa,
        [
            "sensibility_prod_database_url",
            "sensibility_prod_client_id",
            "sensibility_prod_client_secret",
            "sensibility_prod_secret_key",
        ],
    ),
    "sensibility-staging": (
        sensibility_staging_sa,
        [
            "sensibility_staging_database_url",
            "sensibility_staging_client_id",
            "sensibility_staging_client_secret",
            "sensibility_staging_secret_key",
        ],
    ),
    "haruspex-prod": (
        haruspex_prod_sa,
        [
            "haruspex_prod_database_url",
            "haruspex_prod_migrate_database_url",
            "haruspex_prod_jwt_secret",
            "haruspex_prod_idp_client_id",
            "haruspex_prod_idp_client_secret",
        ],
    ),
    "haruspex-staging": (
        haruspex_staging_sa,
        [
            "haruspex_staging_database_url",
            "haruspex_staging_migrate_database_url",
            "haruspex_staging_jwt_secret",
            "haruspex_staging_idp_client_id",
            "haruspex_staging_idp_client_secret",
        ],
    ),
    "comms-prod": (
        comms_prod_sa,
        [
            "comms_prod_resend_api_key",
        ],
    ),
    "comms-staging": (
        comms_staging_sa,
        [
            "comms_staging_resend_api_key",
        ],
    ),
    "bifrost-prod": (
        bifrost_prod_sa,
        [
            "bifrost_prod_oidc_client_id",
            "bifrost_prod_oidc_client_secret",
            "bifrost_prod_session_secret",
            "bifrost_prod_github_token",
            "bifrost_prod_github_token_footstrike",
            "bifrost_prod_neon_api_key",
            "bifrost_prod_preview_api_token",
            "bifrost_prod_allowed_sub",
        ],
    ),
    "bifrost-staging": (
        bifrost_staging_sa,
        [
            "bifrost_staging_oidc_client_id",
            "bifrost_staging_oidc_client_secret",
            "bifrost_staging_session_secret",
            "bifrost_staging_allowed_sub",
        ],
    ),
    "gray-prod": (
        gray_prod_sa,
        [
            "gray_prod_database_url",
            "gray_prod_idp_client_id",
            "gray_prod_idp_client_secret",
            "gray_prod_sentry_dsn",
        ],
    ),
    "gray-staging": (
        gray_staging_sa,
        [
            "gray_staging_database_url",
            "gray_staging_idp_client_id",
            "gray_staging_idp_client_secret",
            "gray_staging_sentry_dsn",
        ],
    ),
    "gray-prod-migrate": (
        gray_prod_migrate_sa,
        [
            "gray_prod_migrate_database_url",
        ],
    ),
    "gray-staging-migrate": (
        gray_staging_migrate_sa,
        [
            "gray_staging_migrate_database_url",
        ],
    ),
}
# Artifact Registry access for ArgoCD Image Updater
argocd_image_updater_ar = projects.IAMMember(
    "argocd-image-updater-ar-access",
    project=project,
    role="roles/artifactregistry.reader",
    member=argocd_image_updater_sa.email.apply(lambda email: f"serviceAccount:{email}"),
)

# Cloud Build read access for bifrost (shows build status in its UI)
bifrost_staging_builds_viewer = projects.IAMMember(
    "bifrost-staging-builds-viewer",
    project=project,
    role="roles/cloudbuild.builds.viewer",
    member=bifrost_staging_sa.email.apply(lambda email: f"serviceAccount:{email}"),
)
bifrost_prod_builds_viewer = projects.IAMMember(
    "bifrost-prod-builds-viewer",
    project=project,
    role="roles/cloudbuild.builds.viewer",
    member=bifrost_prod_sa.email.apply(lambda email: f"serviceAccount:{email}"),
)

# Preview orchestration (prod bifrost only): running a {registry key}-preview-build
# trigger needs cloudbuild.builds.create, which the viewer role above lacks —
# builds.editor is the narrowest predefined role that grants it. The triggers
# also pin service_account=cloud_build_sa, so the caller must additionally be
# allowed to actAs that SA; without the serviceAccountUser binding below, the
# run fails with a second, less obvious 403.
bifrost_prod_builds_editor = projects.IAMMember(
    "bifrost-prod-builds-editor",
    project=project,
    role="roles/cloudbuild.builds.editor",
    member=bifrost_prod_sa.email.apply(lambda email: f"serviceAccount:{email}"),
)
bifrost_prod_act_as_cloud_build_sa = serviceaccount.IAMMember(
    "bifrost-prod-act-as-cloud-build-sa",
    service_account_id=f"projects/{project}/serviceAccounts/754418346661-compute@developer.gserviceaccount.com",
    role="roles/iam.serviceAccountUser",
    member=bifrost_prod_sa.email.apply(lambda email: f"serviceAccount:{email}"),
)

# Secret Manager secrets (structure only - values managed outside Pulumi)
secret_names = [
    # footstrike-api prod
    "footstrike_api_prod_database_url",
    "footstrike_api_prod_google_client_id",
    "footstrike_api_prod_google_client_secret",
    "footstrike_api_prod_oauth_state_secret",
    "footstrike_api_prod_r2_access_key_id",
    "footstrike_api_prod_r2_secret_access_key",
    "footstrike_api_prod_credential_encryption_key",
    # footstrike-api staging
    "footstrike_api_staging_database_url",
    "footstrike_api_staging_google_client_id",
    "footstrike_api_staging_google_client_secret",
    "footstrike_api_staging_oauth_state_secret",
    "footstrike_api_staging_r2_access_key_id",
    "footstrike_api_staging_r2_secret_access_key",
    "footstrike_api_staging_credential_encryption_key",
    # footstrike-api's migrate Job. The neondb_owner connection string (Neon's
    # direct host, not -pooler). Only fitness-api-{env}-migrate-sa can read
    # it: the app connects as app_user, which cannot change the schema, so the
    # app's account must not have this.
    "footstrike_api_prod_migrate_database_url",
    "footstrike_api_staging_migrate_database_url",
    # identity prod
    "identity_prod_database_url",
    "identity_prod_jwt_private_key",
    "identity_prod_resend_api_key",
    "identity_prod_storage_access_key",
    "identity_prod_storage_secret_key",
    "identity_prod_storage_token",
    # identity staging
    "identity_staging_database_url",
    "identity_staging_jwt_private_key",
    "identity_staging_resend_api_key",
    "identity_staging_storage_access_key",
    "identity_staging_storage_secret_key",
    "identity_staging_storage_token",
    # sensibility prod
    "sensibility_prod_database_url",
    "sensibility_prod_client_id",
    "sensibility_prod_client_secret",
    "sensibility_prod_secret_key",
    # sensibility staging
    "sensibility_staging_database_url",
    "sensibility_staging_client_id",
    "sensibility_staging_client_secret",
    "sensibility_staging_secret_key",
    # haruspex prod (rename phase 1; values copied from forecasting_prod_*)
    "haruspex_prod_database_url",
    "haruspex_prod_jwt_secret",
    "haruspex_prod_idp_client_id",
    "haruspex_prod_idp_client_secret",
    # The neondb_owner connection string (direct host, not -pooler), read only by
    # the `migrate` initContainer that applies migrations on deploy; the app
    # itself runs as app_user.
    "haruspex_prod_migrate_database_url",
    # haruspex staging (rename phase 1; values copied from forecasting_staging_*)
    "haruspex_staging_database_url",
    "haruspex_staging_jwt_secret",
    "haruspex_staging_idp_client_id",
    "haruspex_staging_idp_client_secret",
    "haruspex_staging_migrate_database_url",
    # haruspex build (used by Cloud Build, not the app). Keeps its old name:
    # cloudbuild.yaml names it literally, so it moves with the build-side rename.
    "forecasting_sentry_auth_token",
    # comms prod
    "comms_prod_resend_api_key",
    # comms staging
    "comms_staging_resend_api_key",
    # bifrost prod
    "bifrost_prod_oidc_client_id",
    "bifrost_prod_oidc_client_secret",
    "bifrost_prod_session_secret",
    "bifrost_prod_github_token",
    "bifrost_prod_github_token_footstrike",
    "bifrost_prod_neon_api_key",
    "bifrost_prod_preview_api_token",
    # The one identity account (its OIDC sub, a user id) allowed to sign in to
    # bifrost. Not a credential, but the repos are public and bifrost refuses
    # to start without it, so it lives here rather than in a configmap.
    "bifrost_prod_allowed_sub",
    # bifrost staging
    "bifrost_staging_oidc_client_id",
    "bifrost_staging_oidc_client_secret",
    "bifrost_staging_session_secret",
    "bifrost_staging_allowed_sub",
    # gray prod. Only gray-{env}-migrate-sa, the migration Job's account, can
    # read migrate_database_url: it is the database owner's connection string,
    # which bypasses row-level security, so the app's account must not have it.
    "gray_prod_database_url",
    "gray_prod_migrate_database_url",
    "gray_prod_idp_client_id",
    "gray_prod_idp_client_secret",
    # Where the server sends feedback and errors (gray's docs/deploy-runbook.md,
    # "Feedback and error tracking: turning it on"); with no version yet the
    # server reports nothing.
    "gray_prod_sentry_dsn",
    # gray staging
    "gray_staging_database_url",
    "gray_staging_migrate_database_url",
    "gray_staging_idp_client_id",
    "gray_staging_idp_client_secret",
    # Where the server sends feedback and errors (gray's docs/deploy-runbook.md,
    # "Feedback and error tracking: turning it on"); with no version yet the
    # server reports nothing.
    "gray_staging_sentry_dsn",
]
secrets = {}
for name in secret_names:
    secrets[name] = secretmanager.Secret(
        name,
        secret_id=name,
        project=project,
        replication=secretmanager.SecretReplicationArgs(
            auto=secretmanager.SecretReplicationAutoArgs(),
        ),
        opts=pulumi.ResourceOptions(protect=True),
    )

# Per-secret IAM bindings (grant each SA access only to its own secrets)
secret_iam_bindings = {}
for env_key, (sa, secret_list) in secret_access.items():
    for secret_name in secret_list:
        resource_name = f"{env_key}-access-{secret_name}"
        secret_iam_bindings[resource_name] = secretmanager.SecretIamMember(
            resource_name,
            project=project,
            secret_id=secrets[secret_name].secret_id,
            role="roles/secretmanager.secretAccessor",
            member=sa.email.apply(lambda email: f"serviceAccount:{email}"),
        )

# Cloud Build SA access to build-time secrets
cloud_build_sa_email = "754418346661-compute@developer.gserviceaccount.com"
cloud_build_sentry_access = secretmanager.SecretIamMember(
    "cloud-build-access-forecasting_sentry_auth_token",
    project=project,
    secret_id=secrets["forecasting_sentry_auth_token"].secret_id,
    role="roles/secretmanager.secretAccessor",
    member=f"serviceAccount:{cloud_build_sa_email}",
)

# Cloud Build triggers
footstrike_api_build = cloudbuild.Trigger(
    "footstrike-api-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="footstrike-api",
        owner=footstrike_github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="footstrike-api-build",
    project=project,
    service_account=cloud_build_sa,
)
footstrike_dashboard_build = cloudbuild.Trigger(
    "footstrike-dashboard-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="footstrike-dashboard",
        owner=footstrike_github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="footstrike-dashboard-build",
    project=project,
    service_account=cloud_build_sa,
)
identity_build = cloudbuild.Trigger(
    "identity-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="identity",
        owner=github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="identity-build",
    project=project,
    service_account=cloud_build_sa,
)
# Renamed from asset-manager-build. bifrost links a service's builds through
# the "{registry key}-build" trigger, so its registry key moves to
# sensibility alongside.
sensibility_build = cloudbuild.Trigger(
    "sensibility-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="sensibility",
        owner=github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="sensibility-build",
    project=project,
    service_account=cloud_build_sa,
)
# Renamed from forecasting-build alongside bifrost's registry key, which is
# what Orchestrator.TriggerIDs matches trigger names against. The two have to
# move together or preview environments look up a trigger that does not exist.
haruspex_build = cloudbuild.Trigger(
    "haruspex-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="haruspex",
        owner=github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="haruspex-build",
    project=project,
    service_account=cloud_build_sa,
)
comms_build = cloudbuild.Trigger(
    "comms-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="comms",
        owner=github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="comms-build",
    project=project,
    service_account=cloud_build_sa,
)
bifrost_build = cloudbuild.Trigger(
    "bifrost-build",
    filename="cloudbuild.yaml",
    github=cloudbuild.TriggerGithubArgs(
        name="bifrost",
        owner=github_owner,
        push=cloudbuild.TriggerGithubPushArgs(
            branch="^main$",
        ),
    ),
    name="bifrost-build",
    project=project,
    service_account=cloud_build_sa,
)

# Preview builds: manual-invocation triggers (no push event). Run with
#   gcloud builds triggers run {registry key}-preview-build --branch=<branch>
# The build config is pinned to main's cloudbuild-preview.yaml; the build
# *source* is whatever branch the run names. Note RunBuildTrigger accepts
# no substitutions — preview builds are deliberately substitution-free.
#
# The trigger *name* must match bifrost's internal/registry/registry.yaml key
# for the service (what Orchestrator.TriggerIDs looks up), while the GitHub
# *repo* the trigger builds from is that service's own repo — the two aren't
# always equal (asset-manager's repo was asset_manager), so each is sourced
# from its own element of the pair rather than one variable serving both.
# haruspex's pair was unequal too until Sept 2026, when the registry key caught
# up with the repo rename; keeping both elements is what let them differ then.
for preview_key, preview_repo, preview_owner in [
    ("footstrike-api", "footstrike-api", footstrike_github_owner),
    ("footstrike-dashboard", "footstrike-dashboard", footstrike_github_owner),
    ("identity", "identity", github_owner),
    ("haruspex", "haruspex", github_owner),
]:
    cloudbuild.Trigger(
        f"{preview_key}-preview-build",
        name=f"{preview_key}-preview-build",
        project=project,
        service_account=cloud_build_sa,
        source_to_build=cloudbuild.TriggerSourceToBuildArgs(
            uri=f"https://github.com/{preview_owner}/{preview_repo}",
            ref="refs/heads/main",
            repo_type="GITHUB",
        ),
        git_file_source=cloudbuild.TriggerGitFileSourceArgs(
            path="cloudbuild-preview.yaml",
            uri=f"https://github.com/{preview_owner}/{preview_repo}",
            revision="refs/heads/main",
            repo_type="GITHUB",
        ),
    )

# 2nd-gen builds. Gray builds from a 2nd-gen repository connection, where the
# rest of the fleet still uses the 1st-gen GitHub App mapping (the github=
# triggers and the preview loop above). The connection belongs to the eswan18
# GitHub account, not to one repository. It was made once in the console
# (gray's docs/deploy-runbook.md, step 2), which authorised GitHub and stored
# the token itself, so Pulumi only names it: it neither defines nor imports it.
#
# A connection cannot be global, and a 2nd-gen trigger must be in its
# repository's region, so the connection, its repositories and their triggers
# are all in `region`. Moving another eswan18 repository to 2nd gen is a row
# here, in place of its github= trigger above and its row in the preview loop.
#
# Each row is (registry key, GitHub repo, has a preview trigger). As in the
# preview loop, the trigger names follow bifrost's registry key and the
# Repository follows the repo. The preview trigger is manual, like the 1st-gen
# ones: the build file stays main's cloudbuild-preview.yaml, the source is the
# branch the run names. Because these triggers are regional, bifrost reaches
# them only through Cloud Build's locations endpoints.
#
# parent_connection is the connection's name, not its resource path: the
# provider builds each Repository's URL and id as
# projects/{project}/locations/{location}/connections/{parent_connection}/...
github_connection = "github-eswan18"
for build_key, build_repo, build_has_preview in [
    ("gray", "gray", True),
]:
    build_repository = cloudbuildv2.Repository(
        f"{build_repo}-repository",
        name=build_repo,
        location=region,
        parent_connection=github_connection,
        remote_uri=f"https://github.com/{github_owner}/{build_repo}.git",
        project=project,
    )
    # Named <registry key>-build: bifrost's build badge and pipeline link look
    # it up.
    cloudbuild.Trigger(
        f"{build_key}-build",
        filename="cloudbuild.yaml",
        repository_event_config=cloudbuild.TriggerRepositoryEventConfigArgs(
            repository=build_repository.id,
            push=cloudbuild.TriggerRepositoryEventConfigPushArgs(
                branch="^main$",
            ),
        ),
        name=f"{build_key}-build",
        location=region,
        project=project,
        service_account=cloud_build_sa,
    )
    if build_has_preview:
        cloudbuild.Trigger(
            f"{build_key}-preview-build",
            name=f"{build_key}-preview-build",
            location=region,
            project=project,
            service_account=cloud_build_sa,
            source_to_build=cloudbuild.TriggerSourceToBuildArgs(
                repository=build_repository.id,
                ref="refs/heads/main",
                repo_type="GITHUB",
            ),
            git_file_source=cloudbuild.TriggerGitFileSourceArgs(
                path="cloudbuild-preview.yaml",
                repository=build_repository.id,
                revision="refs/heads/main",
                repo_type="GITHUB",
            ),
        )

# Pub/Sub topics and subscriptions for event-driven notifications
# One topic per source service per environment; comms subscribes to all of them.
pubsub_config = {
    "staging": {
        "topics": {
            "footstrike-events-staging": fitness_api_staging_sa,
            "identity-events-staging": identity_staging_sa,
            "sensibility-events-staging": sensibility_staging_sa,
            "haruspex-events-staging": haruspex_staging_sa,
        },
        "subscriber_sa": comms_staging_sa,
        "subscriptions": {
            "comms-staging-footstrike-sub": "footstrike-events-staging",
            "comms-staging-identity-sub": "identity-events-staging",
            "comms-staging-sensibility-sub": "sensibility-events-staging",
            "comms-staging-haruspex-sub": "haruspex-events-staging",
        },
    },
    "prod": {
        "topics": {
            "footstrike-events-prod": fitness_api_prod_sa,
            "identity-events-prod": identity_prod_sa,
            "sensibility-events-prod": sensibility_prod_sa,
            "haruspex-events-prod": haruspex_prod_sa,
        },
        "subscriber_sa": comms_prod_sa,
        "subscriptions": {
            "comms-prod-footstrike-sub": "footstrike-events-prod",
            "comms-prod-identity-sub": "identity-events-prod",
            "comms-prod-sensibility-sub": "sensibility-events-prod",
            "comms-prod-haruspex-sub": "haruspex-events-prod",
        },
    },
}

# Pub/Sub's own service agent: it is what moves a message to a dead-letter
# topic, so it needs to publish there and to subscribe to the source.
pubsub_service_agent = (
    f"serviceAccount:service-{project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
)

# Retry and dead-lettering for every comms subscription. comms nacks any
# message it fails to send, and without these Pub/Sub redelivered it at once,
# forever, until retention dropped it after 7 days: a malformed event or an
# address Resend rejects for good was retried nonstop. Now a nack backs off
# (10s doubling to 10min), and after 15 attempts -- about an hour and a half,
# long enough to ride out a Resend blip -- the message is parked on the
# environment's dead-letter topic instead.
COMMS_MAX_DELIVERY_ATTEMPTS = 15
COMMS_RETRY_POLICY = {"minimum_backoff": "10s", "maximum_backoff": "600s"}

pubsub_topics = {}
for env, env_config in pubsub_config.items():
    # One dead-letter topic per environment, shared by every comms
    # subscription in it. A topic keeps nothing by itself, so it gets a
    # subscription that nothing consumes: that is where dead letters wait to
    # be read, with
    #   gcloud pubsub subscriptions pull comms-dead-letters-{env}-sub --limit=10
    # (add --auto-ack to clear them). It must never expire: an idle
    # subscription is deleted after 31 days by default, and this one is idle
    # by design. The prod one is alerted on below.
    dead_letter_topic = pubsub.Topic(
        f"comms-dead-letters-{env}",
        name=f"comms-dead-letters-{env}",
        project=project,
    )
    pubsub.TopicIAMMember(
        f"comms-dead-letters-{env}-publisher-pubsub-agent",
        project=project,
        topic=dead_letter_topic.name,
        role="roles/pubsub.publisher",
        member=pubsub_service_agent,
    )
    pubsub.Subscription(
        f"comms-dead-letters-{env}-sub",
        name=f"comms-dead-letters-{env}-sub",
        topic=dead_letter_topic.name,
        project=project,
        message_retention_duration="1209600s",  # 14 days
        expiration_policy={"ttl": ""},
    )

    for topic_name, publisher_sa in env_config["topics"].items():
        topic = pubsub.Topic(
            topic_name,
            name=topic_name,
            project=project,
        )
        pubsub_topics[topic_name] = topic

        # Grant the source service permission to publish
        pubsub.TopicIAMMember(
            f"{topic_name}-publisher",
            project=project,
            topic=topic.name,
            role="roles/pubsub.publisher",
            member=publisher_sa.email.apply(lambda email: f"serviceAccount:{email}"),
        )

    subscriber_sa = env_config["subscriber_sa"]
    for sub_name, topic_name in env_config["subscriptions"].items():
        subscription = pubsub.Subscription(
            sub_name,
            name=sub_name,
            topic=pubsub_topics[topic_name].name,
            project=project,
            ack_deadline_seconds=60,
            retry_policy=COMMS_RETRY_POLICY,
            dead_letter_policy={
                "dead_letter_topic": dead_letter_topic.id,
                "max_delivery_attempts": COMMS_MAX_DELIVERY_ATTEMPTS,
            },
        )

        # Dead-lettering acks the message on the source subscription, which
        # the service agent may only do as a subscriber of it.
        pubsub.SubscriptionIAMMember(
            f"{sub_name}-subscriber-pubsub-agent",
            project=project,
            subscription=subscription.name,
            role="roles/pubsub.subscriber",
            member=pubsub_service_agent,
        )

        # Grant comms permission to consume
        pubsub.SubscriptionIAMMember(
            f"{sub_name}-subscriber",
            project=project,
            subscription=subscription.name,
            role="roles/pubsub.subscriber",
            member=subscriber_sa.email.apply(lambda email: f"serviceAccount:{email}"),
        )

# These duplicate the publisher grants the pubsub_config loop above now builds:
# both resources assert (haruspex-*-sa, roles/pubsub.publisher) on the same
# topic. They are kept deliberately, and removing them is not a tidy-up.
#
# GCP holds ONE binding per (member, role). Two Pulumi resources asserting it
# means deleting either issues a real removeIamMember and the binding goes,
# whatever the surviving resource's state says it owns -- and Pulumi will not
# re-assert on the next up, because its state already records the member as
# present. During the teardown this mattered: the loop-built grants were being
# replaced (forecasting-sa -> haruspex-sa) in the same apply that would have
# deleted these, with no ordering guarantee between the two, so prod could have
# been left unable to publish.
#
# To remove them later, delete them and then run `pulumi up --refresh` in the
# same sitting: the refresh notices the loop-built grant's binding is missing
# and re-creates it. Verify with
#   gcloud pubsub topics get-iam-policy haruspex-events-prod
# before considering it done.
for _env_suffix, _sa in (("staging", haruspex_staging_sa), ("prod", haruspex_prod_sa)):
    pubsub.TopicIAMMember(
        f"haruspex-events-{_env_suffix}-publisher-haruspex-sa",
        project=project,
        topic=pubsub_topics[f"haruspex-events-{_env_suffix}"].name,
        role="roles/pubsub.publisher",
        member=_sa.email.apply(lambda email: f"serviceAccount:{email}"),
    )

# Namespaces for the Helm releases that do not create their own. cert-manager
# and ingress-nginx pass create_namespace=True; argocd, argocd-image-updater
# and tailscale-operator do not -- and Helm will not install into a namespace
# that does not exist. Without these two resources a from-scratch `pulumi up`
# fails outright, which made "step 2 creates the Tailscale operator release" in
# the bootstrap runbook untrue: someone had to hand-create both namespaces
# first, and nothing said so.
#
# Adopted by import rather than recreated: deleting either would take ArgoCD or
# the entire tailnet ingress with it.
argocd_namespace = k8s.core.v1.Namespace(
    "argocd",
    metadata={"name": "argocd"},
    opts=pulumi.ResourceOptions(provider=k8s_provider, import_="argocd"),
)

tailscale_namespace = k8s.core.v1.Namespace(
    "tailscale",
    # The `name` label is already on the live namespace; declaring it keeps the
    # import clean. (`kubernetes.io/metadata.name` is server-added, so Pulumi
    # tolerates it undeclared.)
    metadata={"name": "tailscale", "labels": {"name": "tailscale"}},
    opts=pulumi.ResourceOptions(provider=k8s_provider, import_="tailscale"),
)

# ArgoCD (Helm)
argocd_release = k8s.helm.v3.Release(
    "argocd",
    chart="argo-cd",
    version="10.15.0",
    namespace="argocd",
    repository_opts=k8s.helm.v3.RepositoryOptsArgs(
        repo="https://argoproj.github.io/argo-helm",
    ),
    values={
        "server": {
            "resources": {
                "requests": {"cpu": "5m", "memory": "64Mi"},
            },
        },
        "controller": {
            "resources": {
                "requests": {"cpu": "5m", "memory": "64Mi"},
            },
        },
        "repoServer": {
            "resources": {
                "requests": {"cpu": "250m", "memory": "256Mi"},
                "limits": {"cpu": "1", "memory": "1Gi"},
            },
            "livenessProbe": {
                "timeoutSeconds": 10,
                "failureThreshold": 5,
            },
            "readinessProbe": {
                "timeoutSeconds": 5,
                "failureThreshold": 5,
            },
        },
        "redis": {
            "resources": {
                "requests": {"cpu": "5m", "memory": "32Mi"},
            },
        },
        "dex": {"enabled": False},
        "notifications": {"enabled": False},
        "applicationSet": {"enabled": False},
        # Chart 10.0 flipped this default to true. NetworkPolicies are a
        # deliberate no here (personal cluster, 1-2 replicas), and the cluster
        # does not enforce them today; pinning false keeps them from quietly
        # becoming real if Dataplane V2 is ever turned on.
        "global": {"networkPolicy": {"create": False}},
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[argocd_namespace],
    ),
)

argocd_image_updater_release = k8s.helm.v3.Release(
    "argocd-image-updater",
    chart="argocd-image-updater",
    version="1.4.2",
    namespace="argocd",
    repository_opts=k8s.helm.v3.RepositoryOptsArgs(
        repo="https://argoproj.github.io/argo-helm",
    ),
    values={
        "resources": {
            "requests": {"cpu": "5m", "memory": "32Mi"},
        },
        # How image-updater authenticates to Artifact Registry to list tags.
        # Until Oct 2026 this lived only as a hand-added key on the live
        # argocd-image-updater-config ConfigMap, surviving each Helm upgrade by
        # 3-way merge; a rebuild would have dropped it and staging would have
        # silently stopped auto-deploying. The pull secret is gar_pull_secret,
        # below.
        "config": {
            "registries": [
                {
                    "name": "Google Artifact Registry",
                    "prefix": "us-central1-docker.pkg.dev",
                    "api_url": "https://us-central1-docker.pkg.dev",
                    "credentials": "pullsecret:argocd/gar-pull-secret",
                    "default": True,
                },
            ],
        },
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[argocd_namespace],
    ),
)


# Registry credentials for argocd-image-updater. Pulumi mints the service
# account key itself rather than adopting the hand-made one, which is what
# makes this the one bootstrap secret with no human step at all: a rebuild goes
# SA -> key -> secret with nothing to hand-carry. The Feb 2026 USER_MANAGED key
# on this SA should be deleted once this is live.
argocd_image_updater_key = serviceaccount.Key(
    "argocd-image-updater-key",
    service_account_id=argocd_image_updater_sa.name,
)


def _gar_docker_config(b64_private_key: str) -> str:
    """Render a dockerconfigjson for Artifact Registry from a SA key.

    `serviceaccount.Key.private_key` is the base64-encoded key *file*; Artifact
    Registry wants the decoded JSON as the password, under the literal username
    `_json_key`. The `auth` field is the same pair base64'd, which is what
    clients that ignore username/password read instead.
    """
    key_json = base64.b64decode(b64_private_key).decode()
    pair = base64.b64encode(f"_json_key:{key_json}".encode()).decode()
    return json.dumps(
        {
            "auths": {
                f"{region}-docker.pkg.dev": {
                    "username": "_json_key",
                    "password": key_json,
                    "auth": pair,
                }
            }
        }
    )


gar_pull_secret = k8s.core.v1.Secret(
    "gar-pull-secret",
    metadata={"name": "gar-pull-secret", "namespace": "argocd"},
    type="kubernetes.io/dockerconfigjson",
    string_data={
        ".dockerconfigjson": argocd_image_updater_key.private_key.apply(
            _gar_docker_config
        )
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[argocd_image_updater_release],
    ),
)

# ArgoCD's credential template for the private eswan18 repos (footstrike-api
# and footstrike-dashboard went private in July 2026). Without it every
# affected Application reports a ComparisonError -- "failed to list refs:
# authentication required: Repository not found" -- and syncs stop silently
# while `bif promote` appears to do nothing: it still writes the image
# override, ArgoCD just cannot render manifests to apply it.
#
# The PAT expires and Pulumi does not fix that. It only makes renewal
# `pulumi config set --secret github-repocreds-pat` + `pulumi up` rather than a
# hand-rolled `kubectl create secret`.
github_repocreds_secret = k8s.core.v1.Secret(
    "github-eswan18-repocreds",
    metadata={
        "name": "github-eswan18-repocreds",
        "namespace": "argocd",
        # This label is what makes ArgoCD treat the secret as a credential
        # template rather than an inert Opaque secret.
        "labels": {"argocd.argoproj.io/secret-type": "repo-creds"},
    },
    string_data={
        "url": f"https://github.com/{github_owner}",
        "username": github_owner,
        "password": config.require_secret("github-repocreds-pat"),
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[argocd_release],
    ),
)

# Secrets Store CSI Driver (Helm)
csi_secrets_store_release = k8s.helm.v3.Release(
    "csi-secrets-store",
    chart="secrets-store-csi-driver",
    version="1.6.2",
    namespace="kube-system",
    repository_opts=k8s.helm.v3.RepositoryOptsArgs(
        repo="https://kubernetes-sigs.github.io/secrets-store-csi-driver/charts",
    ),
    values={
        "syncSecret": {"enabled": True},
        # Re-fetch mounted secrets and patch synced K8s Secrets when kubelet
        # republishes the volume (requiresRepublish, since 1.6), at most once
        # per rotation-poll-interval (default 2m). Without this,
        # SecretProviderClass changes never reach an already-created synced
        # Secret.
        "enableSecretRotation": True,
    },
    opts=pulumi.ResourceOptions(provider=k8s_provider),
)

# Secret Manager CSI provider plugin (GCP). Vendored verbatim from upstream's
# deploy/provider-gcp-plugin.yaml at v1.19.0: Google publishes no Helm chart
# for it, so the raw manifest is the supported install path. To bump, re-fetch
# the file at the new tag and `pulumi up` (see README).
#
# depends_on is load-bearing on a fresh cluster: the plugin registers its
# socket in the directory the driver watches, so the driver must exist first.
csi_provider_gcp = k8s.yaml.v2.ConfigFile(
    "csi-secrets-store-provider-gcp",
    file="k8s/secrets-store-csi-driver-provider-gcp.yaml",
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[csi_secrets_store_release],
    ),
)

# Tailscale Operator (Helm)
tailscale_operator_release = k8s.helm.v3.Release(
    "tailscale-operator",
    chart="tailscale-operator",
    version="1.104.4",
    namespace="tailscale",
    repository_opts=k8s.helm.v3.RepositoryOptsArgs(
        repo="https://pkgs.tailscale.com/helmcharts",
    ),
    values={
        "oauth": {
            "clientId": config.require_secret("tailscale-oauth-client-id"),
            "clientSecret": config.require_secret("tailscale-oauth-client-secret"),
        },
        "operatorConfig": {
            "defaultTags": ["tag:k8s-operator", "tag:k8s"],
        },
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[tailscale_namespace],
    ),
)

# cert-manager (Helm): browser-valid TLS for custom-domain staging hosts
# (*.staging.footstrike.run, staging.haruspex.fyi, staging.sensibility.money,
# staging.graytasks.com) that stay tailnet-only.
# Issuance uses Let's Encrypt DNS-01 through the Cloudflare API, so it never
# needs public reachability.
#
# One API token per zone, each a Pulumi config secret, each scoped to just its
# own zone: a leaked token can then only touch the zone it belongs to, and
# footstrike.run carries prod plus every preview environment.
#
#   cloudflare-dns-api-token           -> footstrike.run
#   cloudflare-dns-api-token-haruspex  -> haruspex.fyi
#   cloudflare-dns-api-token-sensibility -> sensibility.money
#   cloudflare-dns-api-token-gray      -> graytasks.com
#
# All need Zone:DNS:Edit *and* Zone:Zone:Read — cert-manager resolves a zone
# ID from the DNS name before it can write the _acme-challenge TXT record, and
# Cloudflare's "Edit zone DNS" token template does not include the read.
# Without it the challenge hangs rather than failing with a clear error.
cert_manager_release = k8s.helm.v3.Release(
    "cert-manager",
    chart="cert-manager",
    version="v1.21.3",
    namespace="cert-manager",
    create_namespace=True,
    repository_opts=k8s.helm.v3.RepositoryOptsArgs(
        repo="https://charts.jetstack.io",
    ),
    values={
        "crds": {"enabled": True},
        "resources": {"requests": {"cpu": "5m", "memory": "64Mi"}},
        "cainjector": {"resources": {"requests": {"cpu": "5m", "memory": "64Mi"}}},
        "webhook": {"resources": {"requests": {"cpu": "5m", "memory": "32Mi"}}},
    },
    opts=pulumi.ResourceOptions(provider=k8s_provider),
)

cloudflare_dns_token_secret = k8s.core.v1.Secret(
    "cloudflare-dns-token",
    metadata={
        "name": "cloudflare-dns-token",
        "namespace": "cert-manager",
    },
    string_data={"api-token": config.require_secret("cloudflare-dns-api-token")},
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cert_manager_release],
    ),
)

cloudflare_dns_token_haruspex_secret = k8s.core.v1.Secret(
    "cloudflare-dns-token-haruspex",
    metadata={
        "name": "cloudflare-dns-token-haruspex",
        "namespace": "cert-manager",
    },
    string_data={
        "api-token": config.require_secret("cloudflare-dns-api-token-haruspex")
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cert_manager_release],
    ),
)

cloudflare_dns_token_sensibility_secret = k8s.core.v1.Secret(
    "cloudflare-dns-token-sensibility",
    metadata={
        "name": "cloudflare-dns-token-sensibility",
        "namespace": "cert-manager",
    },
    string_data={
        "api-token": config.require_secret("cloudflare-dns-api-token-sensibility")
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cert_manager_release],
    ),
)

cloudflare_dns_token_gray_secret = k8s.core.v1.Secret(
    "cloudflare-dns-token-gray",
    metadata={
        "name": "cloudflare-dns-token-gray",
        "namespace": "cert-manager",
    },
    string_data={"api-token": config.require_secret("cloudflare-dns-api-token-gray")},
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cert_manager_release],
    ),
)

letsencrypt_dns01_issuer = k8s.apiextensions.CustomResource(
    "letsencrypt-dns01",
    api_version="cert-manager.io/v1",
    kind="ClusterIssuer",
    metadata={"name": "letsencrypt-dns01"},
    spec={
        "acme": {
            "email": "ethanpswan@gmail.com",
            "server": "https://acme-v02.api.letsencrypt.org/directory",
            "privateKeySecretRef": {"name": "letsencrypt-dns01-account-key"},
            # One solver per zone, each with an explicit dnsZones selector so
            # routing never rests on cert-manager's specificity rules: a
            # selectorless solver matches everything, and pairing one with a
            # selectored sibling makes which token gets used a question of
            # precedence rather than of what is written here. A dnsZones entry
            # covers the zone and all of its subdomains, so footstrike.run
            # still carries *.preview.footstrike.run and the staging hosts.
            "solvers": [
                {
                    "selector": {"dnsZones": ["footstrike.run"]},
                    "dns01": {
                        "cloudflare": {
                            "apiTokenSecretRef": {
                                "name": "cloudflare-dns-token",
                                "key": "api-token",
                            }
                        }
                    },
                },
                {
                    "selector": {"dnsZones": ["haruspex.fyi"]},
                    "dns01": {
                        "cloudflare": {
                            "apiTokenSecretRef": {
                                "name": "cloudflare-dns-token-haruspex",
                                "key": "api-token",
                            }
                        }
                    },
                },
                {
                    "selector": {"dnsZones": ["sensibility.money"]},
                    "dns01": {
                        "cloudflare": {
                            "apiTokenSecretRef": {
                                "name": "cloudflare-dns-token-sensibility",
                                "key": "api-token",
                            }
                        }
                    },
                },
                {
                    "selector": {"dnsZones": ["graytasks.com"]},
                    "dns01": {
                        "cloudflare": {
                            "apiTokenSecretRef": {
                                "name": "cloudflare-dns-token-gray",
                                "key": "api-token",
                            }
                        }
                    },
                },
            ],
        }
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[
            cert_manager_release,
            cloudflare_dns_token_secret,
            cloudflare_dns_token_haruspex_secret,
            cloudflare_dns_token_sensibility_secret,
            cloudflare_dns_token_gray_secret,
        ],
    ),
)

# Preview environments: shared namespace holding the wildcard certificate.
# One cert (not per-preview) — Let's Encrypt's duplicate-certificate limit
# (5/week per identical name set) would throttle preview creation otherwise.
# Bifrost copies the secret into each preview namespace at creation time.
previews_namespace = k8s.core.v1.Namespace(
    "previews",
    metadata={"name": "previews"},
    opts=pulumi.ResourceOptions(provider=k8s_provider),
)

preview_wildcard_cert = k8s.apiextensions.CustomResource(
    "preview-wildcard-cert",
    api_version="cert-manager.io/v1",
    kind="Certificate",
    metadata={"name": "preview-footstrike-run-tls", "namespace": "previews"},
    spec={
        "secretName": "preview-footstrike-run-tls",
        "issuerRef": {"name": "letsencrypt-dns01", "kind": "ClusterIssuer"},
        "dnsNames": ["*.preview.footstrike.run"],
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cert_manager_release, previews_namespace],
    ),
)

# ingress-nginx (Helm): routes the custom-domain staging hosts. Its Service is
# a Tailscale LoadBalancer, so the controller gets a stable tailnet device
# (staging-ingress.<tailnet>.ts.net); public grey-cloud CNAMEs for
# staging.footstrike.run / api.staging.footstrike.run resolve to it, and only
# tailnet members can route to the address. Service repos add Ingress
# resources with ingressClassName: nginx + a cert-manager annotation.
ingress_nginx_release = k8s.helm.v3.Release(
    "ingress-nginx",
    chart="ingress-nginx",
    version="4.15.1",
    namespace="ingress-nginx",
    create_namespace=True,
    repository_opts=k8s.helm.v3.RepositoryOptsArgs(
        repo="https://kubernetes.github.io/ingress-nginx",
    ),
    values={
        "controller": {
            "service": {
                "loadBalancerClass": "tailscale",
                "annotations": {"tailscale.com/hostname": "staging-ingress"},
            },
            "resources": {"requests": {"cpu": "10m", "memory": "128Mi"}},
        },
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[tailscale_operator_release],
    ),
)

# cloudflared: the Cloudflare Tunnel connector carrying every prod public
# hostname (*.ethanswan.com, app.footstrike.run, api.footstrike.run). It dials out
# to Cloudflare's edge, so there is no inbound LoadBalancer here to secure.
#
# Hand-applied and tracked nowhere until Aug 2026, which made it the quietest
# hole in a rebuild: every service would come up healthy and simply be
# unreachable from the internet, with nothing failing to point at the cause.
#
# Only the in-cluster connector is IaC. The tunnel itself, its public-hostname
# routing, and the DNS records live in the Cloudflare Zero Trust dashboard as
# remotely-managed config, and a rebuild still needs those recreated by hand.
cloudflared_namespace = k8s.core.v1.Namespace(
    "cloudflared",
    metadata={"name": "cloudflared"},
    # Adopted from the hand-applied original rather than recreated (Aug 2026):
    # deleting this namespace would have taken every prod hostname with it. The
    # import_ option that did the adopting has served its purpose and is gone.
    opts=pulumi.ResourceOptions(provider=k8s_provider),
)

cloudflared_token_secret = k8s.core.v1.Secret(
    "cloudflared-token",
    metadata={"name": "cloudflared-token", "namespace": "cloudflared"},
    string_data={"token": config.require_secret("cloudflared-tunnel-token")},
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cloudflared_namespace],
    ),
)

cloudflared_deployment = k8s.apps.v1.Deployment(
    "cloudflared",
    metadata={"name": "cloudflared", "namespace": "cloudflared"},
    spec={
        "replicas": 2,
        "selector": {"match_labels": {"app": "cloudflared"}},
        "template": {
            "metadata": {"labels": {"app": "cloudflared"}},
            "spec": {
                "containers": [
                    {
                        "name": "cloudflared",
                        "image": "cloudflare/cloudflared:latest",
                        "args": [
                            "tunnel",
                            "--no-autoupdate",
                            "run",
                            "--token",
                            "$(TUNNEL_TOKEN)",
                        ],
                        "env": [
                            {
                                "name": "TUNNEL_TOKEN",
                                "value_from": {
                                    "secret_key_ref": {
                                        "name": "cloudflared-token",
                                        "key": "token",
                                    },
                                },
                            },
                        ],
                        # Steady state measures 6m CPU / 24Mi. These requests
                        # exist mainly to get off BestEffort QoS: without them
                        # the connector for all prod ingress is the first pod
                        # evicted under node memory pressure.
                        "resources": {
                            "requests": {"cpu": "10m", "memory": "64Mi"},
                        },
                    },
                ],
            },
        },
    },
    opts=pulumi.ResourceOptions(
        provider=k8s_provider,
        depends_on=[cloudflared_token_secret],
    ),
)

# Uptime checks: probe each prod app's health endpoint through the full public
# path (Cloudflare edge -> tunnel -> cloudflared -> service -> pod), catching
# outages the in-cluster restart alert can't see. US-only; the API requires a
# minimum of 3 probe locations, so this is the smallest allowed footprint.
prod_health_checks = {
    # The dashboard is on the app subdomain; the footstrike.run apex is the
    # static landing site served by a Cloudflare Worker, which has no /health.
    "footstrike-dashboard": ("app.footstrike.run", "/health"),
    "footstrike-api": ("api.footstrike.run", "/health"),
    "identity": ("identity.ethanswan.com", "/health"),
    "haruspex": ("haruspex.fyi", "/api/health"),
    "sensibility": ("sensibility.money", "/health"),
    "bifrost": ("bifrost.ethanswan.com", "/health"),
    # /api/live never touches the database. Gray's database suspends when
    # idle, and a check on /api/health every minute would keep it awake.
    "gray": ("app.graytasks.com", "/api/live"),
}

# What a healthy answer's body must contain, for the apps whose answer is
# known. Without a match any 200 passes, including a page from somewhere else
# if a tunnel route pointed at the wrong service. The match adds no executions.
prod_health_check_bodies = {
    # Gray's /api/live answers {"status":"ok"}.
    "gray": '"status":"ok"',
}

for app, (host, path) in prod_health_checks.items():
    monitoring.UptimeCheckConfig(
        f"{app}-prod-uptime",
        display_name=f"{app} prod health",
        project=project,
        period="60s",
        timeout="10s",
        selected_regions=["USA_OREGON", "USA_IOWA", "USA_VIRGINIA"],
        http_check={
            "path": path,
            "port": 443,
            "use_ssl": True,
            "validate_ssl": True,
            "request_method": "GET",
        },
        content_matchers=(
            [{"content": prod_health_check_bodies[app], "matcher": "CONTAINS_STRING"}]
            if app in prod_health_check_bodies
            else None
        ),
        monitored_resource={
            "type": "uptime_url",
            "labels": {"project_id": project, "host": host},
        },
    )

# The email channel every alert routes to. The console-made original was
# adopted by import in Aug 2026 rather than replaced, because a NEW email
# channel starts unverified, and an unverified channel accepts alerts and
# silently delivers nothing until someone clicks a link in a confirmation mail.
# That still applies to a from-scratch rebuild, where this resource does get
# created: verify it by mail or the cluster is unmonitored while looking fine.
#
# This replaces a hardcoded channel ID, which was a bootstrap landmine: on a
# fresh project that ID resolves to nothing, so `pulumi up` failed outright
# until someone hand-edited this file.
alert_email_channel = monitoring.NotificationChannel(
    "alert-email",
    display_name="ethanpswan@gmail.com",
    type="email",
    project=project,
    labels={"email_address": "ethanpswan@gmail.com"},
    enabled=True,
)

# One policy covers all uptime checks (grouped by host, so each app alerts
# independently and future checks are included automatically).

monitoring.AlertPolicy(
    "prod-uptime-alert",
    display_name="Prod Uptime Check Failure",
    project=project,
    combiner="OR",
    conditions=[
        {
            "display_name": "Health endpoint failing from multiple locations",
            "condition_threshold": {
                "filter": (
                    'metric.type="monitoring.googleapis.com/uptime_check/check_passed"'
                    ' AND resource.type="uptime_url"'
                ),
                "aggregations": [
                    {
                        "alignment_period": "120s",
                        "per_series_aligner": "ALIGN_NEXT_OLDER",
                        "cross_series_reducer": "REDUCE_COUNT_FALSE",
                        "group_by_fields": ["resource.label.host"],
                    }
                ],
                "comparison": "COMPARISON_GT",
                "threshold_value": 1,
                "duration": "180s",
                "trigger": {"count": 1},
            },
        }
    ],
    notification_channels=[alert_email_channel.name],
    documentation={
        "content": (
            "A prod health endpoint has been failing its uptime check from"
            " multiple US locations for 3+ minutes. The full public path is"
            " affected (Cloudflare tunnel -> cloudflared -> service -> pod).\n\n"
            "Expected during the GKE maintenance window (08:00-12:00 UTC)"
            " while the single node upgrades.\n\n"
            "Triage: `kubectl get pods -A | grep -v Running`, then"
            " `kubectl get pods -n cloudflared` and `bif status <app>`."
        ),
        "mime_type": "text/markdown",
    },
)

# Transcribed verbatim from the console-created policy, which was then adopted
# by import rather than rebuilt: this alert has been live since Feb 2026 and
# replacing it would have meant a window with no crash-loop alerting. The odd
# filter spacing, the 0s duration and the 3-day autoClose are the console's
# own, kept byte-for-byte so that import landed as an import, not an update.
# Leave them alone unless you mean to change the alert.
monitoring.AlertPolicy(
    "pod-crash-loop-alert",
    display_name="Pod Crash Loop",
    project=project,
    combiner="OR",
    enabled=True,
    conditions=[
        {
            "display_name": "Kubernetes Container - Restart count",
            "condition_threshold": {
                "filter": (
                    'resource.type = "k8s_container" AND metric.type ='
                    ' "kubernetes.io/container/restart_count"'
                ),
                "aggregations": [
                    {
                        "alignment_period": "300s",
                        "per_series_aligner": "ALIGN_DELTA",
                    }
                ],
                "comparison": "COMPARISON_GT",
                "threshold_value": 1,
                "duration": "0s",
                "trigger": {"count": 1},
            },
        }
    ],
    notification_channels=[alert_email_channel.name],
    alert_strategy={
        "auto_close": "259200s",
        "notification_prompts": ["OPENED"],
    },
    documentation={
        "content": (
            "A pod in the cluster has restarted multiple times, indicating a"
            " possible crash loop.\n\nTo find the problem pod:\nkubectl get"
            " pods -A | grep -v Running\n\nTo see recent events:\nkubectl get"
            " events -A --sort-by='.lastTimestamp' | tail -20\n\nTo get logs"
            " from the crashing container:\nkubectl logs -n <namespace>"
            " <pod-name> --previous"
        ),
        "mime_type": "text/markdown",
        "subject": "GCP Pod Crash Loop",
    },
)

# A comms email in prod gave up after every retry and was dead-lettered (see
# the Pub/Sub section). Nothing else would say so: comms acked nothing, the
# reader got nothing, and the message just sits there.
monitoring.AlertPolicy(
    "comms-dead-letter-alert",
    display_name="Comms Dead Letters",
    project=project,
    combiner="OR",
    enabled=True,
    conditions=[
        {
            "display_name": "Undelivered messages on comms-dead-letters-prod-sub",
            "condition_threshold": {
                "filter": (
                    'resource.type = "pubsub_subscription" AND metric.type ='
                    ' "pubsub.googleapis.com/subscription/num_undelivered_messages"'
                    " AND resource.label.subscription_id ="
                    ' "comms-dead-letters-prod-sub"'
                ),
                "aggregations": [
                    {
                        "alignment_period": "300s",
                        "per_series_aligner": "ALIGN_MAX",
                    }
                ],
                "comparison": "COMPARISON_GT",
                "threshold_value": 0,
                "duration": "0s",
                "trigger": {"count": 1},
            },
        }
    ],
    notification_channels=[alert_email_channel.name],
    alert_strategy={
        "auto_close": "259200s",
        "notification_prompts": ["OPENED"],
    },
    documentation={
        "content": (
            "comms failed to send at least one prod email after every retry,"
            " and Pub/Sub moved it to the dead-letter subscription.\n\nTo see"
            " them (correlation_id and event_type are in each body):\ngcloud"
            " pubsub subscriptions pull comms-dead-letters-prod-sub --limit=10"
            "\n\nThen find why in comms' logs:\nkubectl logs -n comms-prod"
            " deploy/comms | grep <correlation_id>\n\nOnce handled, clear them"
            " by pulling again with --auto-ack. The alert closes when the"
            " subscription is empty."
        ),
        "mime_type": "text/markdown",
        "subject": "GCP Comms Dead Letters",
    },
)

# Gray production logged an error: its server (container gray, JSON lines
# with "level":"ERROR", which every 5xx answer but a 503 logs, and a
# recovered panic too, its stack a JSON field), its migrate Job (container
# migrate, slog's text lines with level=ERROR), or its nightly backup
# (CronJob gray-backup, containers backup-dump and backup-upload, a
# level=ERROR text line on any failure).
#
# Or a Gray binary died where no log line could say so. Go then writes plain
# text: "panic: ..." for an unrecovered panic, "fatal error: ..." for a
# runtime fatal (concurrent map writes, the runtime's own out of memory), and,
# when the Postgres parser's C code overflows its stack, which nothing can
# recover, "SIGSEGV: segmentation violation" then "signal arrived during cgo
# execution". Those terms apply to gray and migrate only, the Go binaries;
# neither writes any other text but migrate's slog lines. A kernel OOM kill
# prints nothing: that restart is the Pod Crash Loop alert's.
#
# Matched on Gray's own level, never on severity: GKE gives every non-JSON
# line on stderr severity ERROR, so the migrate Job's level=INFO lines are
# ERROR there, and a severity filter would mail on every deploy. And the
# match is case-insensitive, while kube-system's collectors log JSON with
# level "error", so the namespace and container terms are what keep the rest
# of the cluster out. A new container in gray-prod whose errors should alert
# has to join the container list. Every group is in parentheses: in this
# query language OR binds tighter than AND.
#
# One incident at a time: further errors while it is open send at most one
# email per 5 minutes, and it closes 30 minutes (the minimum) after the
# last. No label extractors, so the email carries this text and a link,
# never log content. Free until at least 2027-09-01; then $0.35 a month.
monitoring.AlertPolicy(
    "gray-prod-error-alert",
    display_name="Gray Prod Errors",
    project=project,
    combiner="OR",
    enabled=True,
    conditions=[
        {
            "display_name": "An error or a crash in gray-prod",
            "condition_matched_log": {
                "filter": (
                    'resource.type="k8s_container"'
                    ' AND resource.labels.namespace_name="gray-prod"'
                    " AND ("
                    # Any of Gray's containers, at level ERROR.
                    '(resource.labels.container_name=("gray" OR "migrate"'
                    ' OR "backup-dump" OR "backup-upload")'
                    ' AND (jsonPayload.level="ERROR" OR textPayload:"level=ERROR"))'
                    # A Go binary of Gray's dying.
                    ' OR (resource.labels.container_name=("gray" OR "migrate")'
                    ' AND (textPayload:"panic:" OR textPayload:"fatal error:"'
                    ' OR textPayload:"signal arrived during cgo execution"))'
                    ")"
                ),
            },
        }
    ],
    notification_channels=[alert_email_channel.name],
    alert_strategy={
        "notification_rate_limit": {"period": "300s"},
        "auto_close": "1800s",
        "notification_prompts": ["OPENED"],
    },
    documentation={
        "content": (
            "Gray's production server, its migrate Job or its nightly backup"
            " logged a line at ERROR (the server logs every 5xx answer but a"
            " 503 so), or the server or migrate crashed (a Go panic, a fatal"
            " error, or a signal in the Postgres parser's C code).\n\n"
            "The server's (add --previous if the pod has restarted since, as"
            " it will have after a crash):\n"
            '`kubectl -n gray-prod logs deploy/gray | grep \'"level":"ERROR"\'`'
            "\n\nThe migrate Job's:\n"
            "`kubectl -n gray-prod logs job/gray-migrate | grep level=ERROR`"
            "\n\nThe backup's, in the newest job of cronjob/gray-backup:\n"
            "`kubectl -n gray-prod get jobs --sort-by=.metadata.creationTimestamp`"
            ", then\n`kubectl -n gray-prod logs job/<that job> --all-containers`"
            "\n\nFurther errors send at most one email per 5 minutes; the"
            " incident closes 30 minutes after the last."
        ),
        "mime_type": "text/markdown",
        "subject": "GCP Gray Prod Errors",
    },
)

# Cloudflare R2: footstrike-api's raw workout archive, one bucket per
# environment. These hold the most sensitive data in the fleet — per-sample
# heart rate and GPS routes, including routes from users' homes — and they are
# the ONLY copy of it: R2 has no backup, and Postgres holds only what is
# derived from these files. (footstrike-api/docs/DATA-PRIVACY.md is the
# reference for what is stored and when it is deleted.)
#
# Guard rails, because replacing or deleting a bucket destroys the archive:
#   - protect:          `pulumi up` refuses any plan that would delete one.
#   - retain_on_delete: even `pulumi destroy`, or removing the resource from
#                       this file, leaves the real bucket alone.
#   - ignore_changes on location: Cloudflare honours location only when a
#                       bucket is first created, so a diff there could never be
#                       applied in place.
#
# A bucket can be neither renamed nor moved to another jurisdiction. Either is
# a new bucket, a copy of every object, and a cutover — which is how these came
# to exist: until October 2026 the archive lived in fitness-hae-raw-{env}
# (named for the pre-rename service and for Health Auto Export, a source since
# retired), and was copied here. Naming, for whoever adds the next one:
# footstrike-raw-{env} is the default jurisdiction; if data ever has to live in
# a particular place, that is a new bucket with the place appended —
# footstrike-raw-{env}-eu — never a change to one of these.
#
# Still by hand, deliberately:
#   - The R2 access keys (footstrike_api_{env}_r2_access_key_id / _secret in
#     Secret Manager). Each is scoped to its own bucket with object read/write
#     only.
#   - Lifecycle rules and custom domains. There should be none beyond
#     Cloudflare's default multipart-upload cleanup; a lifecycle rule that
#     expires objects would silently delete the archive.
#
# cloudflare-r2-api-token is its own token — Account > Workers R2 Storage >
# Edit — separate from the zone-scoped DNS tokens above, which cannot see R2.
cloudflare_account_id = "8f74e735ece73e939bbe9e4c7e791e4a"
cloudflare_r2_provider = cloudflare.Provider(
    "cloudflare-r2",
    api_token=config.require_secret("cloudflare-r2-api-token"),
)

for r2_env in ("prod", "staging"):
    r2_bucket_name = f"footstrike-raw-{r2_env}"
    r2_bucket = cloudflare.R2Bucket(
        r2_bucket_name,
        account_id=cloudflare_account_id,
        name=r2_bucket_name,
        jurisdiction="default",
        # Eastern North America, near the cluster (us-central1). Only read
        # when a bucket is created; see ignore_changes.
        location="enam",
        storage_class="Standard",
        opts=pulumi.ResourceOptions(
            provider=cloudflare_r2_provider,
            protect=True,
            retain_on_delete=True,
            ignore_changes=["location"],
        ),
    )
    # The bucket's public r2.dev URL, pinned OFF: with it on, anyone holding
    # the URL can read every object without credentials. footstrike-api only
    # ever uses the authenticated S3 endpoint, so nothing depends on it. It
    # does not cover a custom domain attached to the bucket, which is a
    # separate way of exposing one.
    cloudflare.R2ManagedDomain(
        f"{r2_bucket_name}-public-access-off",
        account_id=cloudflare_account_id,
        bucket_name=r2_bucket.name,
        jurisdiction="default",
        enabled=False,
        opts=pulumi.ResourceOptions(provider=cloudflare_r2_provider),
    )

# Cloud Storage: Gray production's nightly database dumps, the only copy of
# its data outside Neon. A CronJob in gray-prod writes them as
# gray-prod-migrate-ksa, so through Workload Identity as gray-prod-migrate-sa,
# the account that already reads the owner's connection string the dump needs.
# The stack output gray_backups_bucket gives the name for Gray's manifests.
#
# That account may only create objects here (roles/storage.objectCreator): it
# cannot list, read, overwrite or delete them, since replacing an object needs
# delete, so a compromised pod cannot destroy earlier dumps. Hence no
# versioning: no object is ever replaced, so there is no earlier version to
# keep. The lifecycle rule deletes each dump 90 days after it was written.
#
# The retention policy keeps every dump for its first 30 days whatever IAM
# allows: until then no one can delete or replace it. 30 days, well under the
# lifecycle's 90, because a lifecycle rule waits for the retention period
# before it deletes. Unlocked: locking can never be undone, so that is the
# owner's decision. Soft delete is Cloud Storage's default, written out: a
# deleted dump, the lifecycle's included, can be restored for 7 days.
#
# The IAM policy is authoritative, unlike the IAMMember bindings elsewhere in
# this file. A new bucket's default policy also lets project editors read and
# delete its objects, and viewers read them, and the project's editors include
# the Compute Engine default service account, which Cloud Build and the GKE
# nodes run as. Here only the project's owners keep that, through the same two
# legacy roles the default gives them.
#
# protect and retain_on_delete as on the R2 buckets above. Within Cloud
# Storage's free 5 GB-months of Standard storage in us-central1.
gray_backups_bucket = storage.Bucket(
    "gray-backups-prod",
    name="gray-backups-prod",
    project=project,
    location=region,
    storage_class="STANDARD",
    uniform_bucket_level_access=True,
    public_access_prevention="enforced",
    lifecycle_rules=[
        {
            "action": {"type": "Delete"},
            "condition": {"age": 90},
        }
    ],
    retention_policy={
        "retention_period": "2592000",  # 30 days
        "is_locked": False,
    },
    soft_delete_policy={"retention_duration_seconds": 604800},  # 7 days
    opts=pulumi.ResourceOptions(protect=True, retain_on_delete=True),
)
storage.BucketIAMPolicy(
    "gray-backups-prod-iam-policy",
    bucket=gray_backups_bucket.name,
    policy_data=organizations.get_iam_policy_output(
        bindings=[
            {
                "role": "roles/storage.objectCreator",
                "members": [
                    gray_prod_migrate_sa.email.apply(
                        lambda email: f"serviceAccount:{email}"
                    )
                ],
            },
            {
                "role": "roles/storage.legacyBucketOwner",
                "members": [f"projectOwner:{project}"],
            },
            {
                "role": "roles/storage.legacyObjectOwner",
                "members": [f"projectOwner:{project}"],
            },
        ]
    ).policy_data,
)

# Gray reads an object only after checking the corresponding image row.
# A UUID is enough to create, read or retire it. Neither app needs to list
# objects, restore deleted versions, change IAM or access the other bucket.
gray_image_role = projects.IAMCustomRole(
    "gray-image-objects",
    project=project,
    role_id="grayImageObjects",
    title="Gray image objects",
    permissions=[
        "storage.objects.create",
        "storage.objects.get",
        "storage.objects.delete",
    ],
)
for env, app_sa, recovery_days in (
    ("prod", gray_prod_sa, 90),
    ("staging", gray_staging_sa, 7),
):
    # Keep deleted production images recoverable for as long as database
    # dumps can refer to them. A live task's images never age out.
    images = storage.Bucket(
        f"gray-images-{env}",
        name=f"{project}-gray-images-{env}",
        project=project,
        location=region,
        storage_class="STANDARD",
        uniform_bucket_level_access=True,
        public_access_prevention="enforced",
        soft_delete_policy={"retention_duration_seconds": recovery_days * 86400},
        opts=pulumi.ResourceOptions(protect=True, retain_on_delete=True),
    )
    # As on the backup bucket, replace the default grants to project
    # viewers and editors. The migration and backup Jobs have no binding.
    storage.BucketIAMPolicy(
        f"gray-images-{env}-iam-policy",
        bucket=images.name,
        policy_data=organizations.get_iam_policy_output(
            bindings=[
                {
                    "role": gray_image_role.name,
                    "members": [
                        app_sa.email.apply(lambda email: f"serviceAccount:{email}")
                    ],
                },
                {
                    "role": "roles/storage.legacyBucketOwner",
                    "members": [f"projectOwner:{project}"],
                },
                {
                    "role": "roles/storage.legacyObjectOwner",
                    "members": [f"projectOwner:{project}"],
                },
            ]
        ).policy_data,
    )
    pulumi.export(f"gray_images_{env}_bucket", images.name)

# Export cluster info
pulumi.export("cluster_name", main_cluster.name)
pulumi.export("cluster_endpoint", main_cluster.endpoint)
pulumi.export(
    "registry_url",
    container_registry.id.apply(
        lambda id: f"{region}-docker.pkg.dev/{project}/containers"
    ),
)
# For Gray's backup CronJob
pulumi.export("gray_backups_bucket", gray_backups_bucket.name)
