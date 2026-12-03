#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Cloud credential validation routines"""

import logging
import json
import warnings

from google.api_core import exceptions as google_exceptions
from google.auth import exceptions as auth_exceptions
from google.cloud import storage
from google.oauth2 import service_account

from . import utils

logger = logging.getLogger(__name__)

# What Terraform's GCS backend needs to read, write and lock a resource's
# state in the state bucket.
STATE_BUCKET_PERMISSIONS = (
    "storage.objects.create",
    "storage.objects.delete",
    "storage.objects.get",
    "storage.objects.list",
)


# What deploying a cluster's per-role service accounts needs beyond the other
# roles a credential holds: each account's least-privilege custom role
# (community/modules/iam/service-account-profiles), from roles/iam.roleAdmin.
CUSTOM_ROLE_PERMISSIONS = (
    "iam.roles.create",
    "iam.roles.delete",
    "iam.roles.get",
    "iam.roles.undelete",
    "iam.roles.update",
)


def validate_credential(cloud_provider, credential_detail):
    """communicate with a cloud provider to validate a credential"""

    validated = False
    if cloud_provider == "GCP":
        validated = _validate_credential_gcp(credential_detail)

    return validated


def _validate_credential_gcp(credential_detail):

    # catch errors for incorrect format
    try:
        info = json.loads(credential_detail)
    except Exception as err:  # pylint: disable=broad-except
        logger.info("Failed to parse credential Json: %s", err)
        return False

    # I've seen different error conditions, including a warning to indicate
    # corrupted private key. Need to catch that but not other harmless warnings.
    warnings.simplefilter("ignore", ResourceWarning)
    warnings.simplefilter("error", UserWarning)
    try:
        service_account.Credentials.from_service_account_info(
            info
        )
    except Exception as err: #pylint: disable=broad-except
        logger.info("Credential validation failed: %s", err)
        return False

    return True


def check_state_bucket_access(credential_detail):
    """Return a warning if a GCP credential cannot use the state bucket.

    Asks the bucket (testIamPermissions) which of STATE_BUCKET_PERMISSIONS
    the credential's service account holds: this writes nothing, needs no
    permission and includes project-level roles. The front end never grants
    access itself; the warning tells an administrator how. Returns None if
    every permission is held.
    """
    info = json.loads(credential_detail)
    email = info.get("client_email")
    server = utils.load_config()["server"]
    bucket = server.get("terraform_state_bucket")
    if not bucket:
        return (
            f"Could not check whether service account {email} can use the "
            "Terraform state bucket: the server configuration names no "
            "terraform_state_bucket. Provisioning will fail until it does."
        )

    creds = service_account.Credentials.from_service_account_info(info)
    client = storage.Client(project=info.get("project_id"), credentials=creds)
    # One try with a short timeout: this runs inside the registration request.
    try:
        granted = client.bucket(bucket).test_iam_permissions(
            list(STATE_BUCKET_PERMISSIONS), timeout=30, retry=None
        )
    except google_exceptions.NotFound:
        return (
            f"Could not check whether service account {email} can use the "
            f"Terraform state bucket gs://{bucket}: the bucket was not found. "
            "Provisioning will fail until it exists and this account can use it."
        )
    except (google_exceptions.GoogleAPICallError,
            auth_exceptions.GoogleAuthError) as err:
        logger.warning("State bucket access check for %s failed: %s", email, err)
        return (
            f"Could not check whether service account {email} can use the "
            f"Terraform state bucket gs://{bucket}: {err}"
        )

    missing = sorted(set(STATE_BUCKET_PERMISSIONS) - set(granted))
    if not missing:
        return None
    deployment = server.get("deployment_name") or "<deployment_name>"
    sb_dir = f"tf/state_bucket/deployments/{deployment}"
    return (
        f"Service account {email} cannot read and write the Terraform state "
        f"bucket gs://{bucket} (missing {', '.join(missing)}), so provisioning "
        "with this credential will fail until it can. On the machine TKFE was "
        "deployed from, add this line to state_bucket_writers in "
        f"{sb_dir}/admin.auto.tfvars: "
        f'"serviceAccount:{email}", '
        f"then run: terraform -chdir={sb_dir} apply"
    )


def check_custom_role_access(credential_detail):
    """Return a warning if a GCP credential cannot manage custom IAM roles in
    its project, which deploying a cluster needs (CUSTOM_ROLE_PERMISSIONS).
    Asks the project (testIamPermissions), which writes nothing. Returns None
    if every permission is held."""
    import googleapiclient.discovery  # pylint: disable=import-outside-toplevel
    import googleapiclient.errors  # pylint: disable=import-outside-toplevel

    info = json.loads(credential_detail)
    email, project = info.get("client_email"), info.get("project_id")
    creds = service_account.Credentials.from_service_account_info(info)
    client = googleapiclient.discovery.build(
        "cloudresourcemanager", "v1", credentials=creds, cache_discovery=False
    )
    try:
        granted = client.projects().testIamPermissions(
            resource=project,
            body={"permissions": list(CUSTOM_ROLE_PERMISSIONS)},
        ).execute(num_retries=0).get("permissions", [])
    except (googleapiclient.errors.Error, auth_exceptions.GoogleAuthError) as err:
        logger.warning("Custom role access check for %s failed: %s", email, err)
        return (
            f"Could not check whether service account {email} can manage "
            f"custom IAM roles in project {project}: {err}"
        )
    missing = sorted(set(CUSTOM_ROLE_PERMISSIONS) - set(granted))
    if not missing:
        return None
    return (
        f"Service account {email} cannot manage custom IAM roles in project "
        f"{project} (missing {', '.join(missing)}), so creating a cluster with "
        "this credential will fail. Grant it roles/iam.roleAdmin: "
        f"gcloud projects add-iam-policy-binding {project} "
        f'--member="serviceAccount:{email}" --role="roles/iam.roleAdmin"'
    )
