# 02 — Identity & Access

Who can log in, with what permissions, and how those permissions are wired together.

## CAMPPS sign-in and deployment identities

WorkOS AuthKit handles hosted sign-in for CAMPPS product users. Operators use
AWS IAM Identity Center to access AWS accounts. GitHub Actions assumes the
deployment role for each service through OpenID Connect. The service registry
and the deployment role stack define the repository and environment that each
role trusts. See the [service registry](../../infiquetra_aws_infra/campps_service_registry.py)
and [deployment roles](../../infiquetra_aws_infra/campps_deploy_roles_stack.py).

On 2026-11-29, the operator retired the two legacy Amazon Cognito test user
pools and the associated identity pool in CAMPPS nonproduction. Keep these
resources retired. When a test needs AWS access, use its assigned QA permission
set or repository test role. The three legacy roles retained
after cleanup must stay free of inline and attached policies.

## Top-level facts

| Field | Value |
|---|---|
| Identity Center instance | `arn:aws:sso:::instance/ssoins-7223f05fc9da6e24` |
| Identity store ID | `d-90676975b4` |
| SSO portal URL | `https://d-90676975b4.awsapps.com/start` |
| Identity source | AWS-managed Identity Store (not federated to external IdP) |
| Users | 1 (`jefcox`) |
| Groups | 1 (`Administrators`, no members shown via API) |
| Permission sets | Live audit: 13 (2 legacy AWS-default + 11 CDK-managed); CDK target: 14 (2 legacy + 12 CDK-managed) |
| Account assignments | Live audit: 6 direct legacy assignments; CDK target adds 4 optional group assignments when group IDs are supplied |

> **Status note (2026-05-06):** The live audit values above describe what was observed in AWS before this foundation update. The source now defines the target Identity Center assignments and workload deploy roles, but deployment still needs an explicit preflight and approval.

## Users

| User | Display Name | User ID |
|---|---|---|
| `jefcox` | Jeffrey Cox | `90676975b4-c8e7f90d-ea45-4f5e-9715-bb483f59c11c` |

## Groups

| Group | Members |
|---|---|
| `Administrators` | 0 (group exists but is empty per `list-group-memberships`) |

## Permission sets — the full table

Two layers exist: **legacy** sets created when SSO was first turned on (2021), and **CDK-managed** sets created by `SSOStack` (deployed 2026-04-25).

### Legacy (NOT in CDK code — managed manually)

| Name | Session | Managed Policies | Notes |
|---|---|---|---|
| `AdministratorAccess` | `PT12H` | `AdministratorAccess`, `Billing`, `AWSBillingConductorFullAccess`, `AWSBillingReadOnlyAccess` | Bumped from PT1H → PT12H on 2026-04-25 (CLI). What `jefcox` actually uses today. |
| `Billing` | `PT12H` | `Billing` | Pre-existing parallel to BillingManager |

### CDK-managed (in `infiquetra_aws_infra/sso_stack.py`)

| Name | Session | Managed Policies | Description |
|---|---|---|---|
| `CoreAdministrator` | `PT4H` | `AdministratorAccess` | Admin access for Core OU (shared services) |
| `SecurityAuditor` | `PT8H` | `ReadOnlyAccess`, `SecurityAudit` | Read-only audit role |
| `BillingManager` | `PT12H` | `Billing` | Finance / billing operators |
| `MediaDeveloper` | `PT8H` | `PowerUserAccess` | Developer access for Media business unit |
| `MediaAdministrator` | `PT4H` | `AdministratorAccess` | Admin access for Media |
| `AppsDeveloper` | `PT8H` | `PowerUserAccess` | Developer access for Apps |
| `AppsAdministrator` | `PT4H` | `AdministratorAccess` | Admin access for Apps |
| `CAMPPSDeveloper` | `PT8H` | CAMPPS inline policy only | Inspect nonproduction workloads, query logs, and read packages from the CAMPPS CodeArtifact index |
| `CAMPPSProductionBreakGlassAdministrator` | `PT4H` | `AdministratorAccess` | Emergency administrator access for CAMPPS production workloads |
| `ConsultingDeveloper` | `PT8H` | `PowerUserAccess` | Developer access for Consulting |
| `ConsultingAdministrator` | `PT4H` | `AdministratorAccess` | Admin access for Consulting |
| `ReadOnlyAccess` | `PT4H` | `ReadOnlyAccess` | Generic read-only |
| `CAMPPSQAReadOnly` | `PT4H` | `ViewOnlyAccess` + CAMPPS QA inline policy | team-hermod QA agents, CAMPPS nonprod only (logs/metrics/X-Ray read; denies IAM/SSO/STS role assumption and data-plane reads/writes) |

For local `uv lock` and `uv sync`, the `campps-nonprod` developer profile can obtain a CodeArtifact token for the `infiquetra` domain and read the `infiquetra/campps` repository in `us-east-1`. Publishing packages uses a separate identity. Service workflows deploy workloads. Live nonprod end-to-end tests use the service workflow or a profile authorized for the test's operations.

`★ Tier convention:`

- **Administrator** sets get `PT4H` — short session for high-privilege roles
- **Developer** sets get `PT8H` — full work-day session
- **Billing** sets get `PT12H` — long session for periodic financial reporting work
- **Audit** sets get `PT8H` — work-day for read-only forensics

The legacy `AdministratorAccess` was bumped to PT12H (out-of-band) for debugging convenience. The CDK-managed admin sets are still PT4H — see `Maybe` item in [QUEUED](../engineering-journal/QUEUED.md) about bumping `CoreAdministrator` to match.

## Who has what access right now

Six SSO account assignments — all on `jefcox` directly (no group-based assignments).

| Account | Permission Set | Principal |
|---|---|---|
| `infiquetra` (mgmt) | `AdministratorAccess` (legacy) | USER `jefcox` |
| `infiquetra` (mgmt) | `Billing` (legacy) | USER `jefcox` |
| `campps-prod` | `AdministratorAccess` (legacy) | USER `jefcox` |
| `campps-prod` | `Billing` (legacy) | USER `jefcox` |
| `campps-nonprod` | `AdministratorAccess` (legacy) | USER `jefcox` |
| `campps-nonprod` | `Billing` (legacy) | USER `jefcox` |

**Important**: The six rows above are live legacy assignments from the last audit. The CDK target now supports group-based assignments, but those assignments are conditional and only materialize when the deployment supplies non-empty group IDs.

## CDK target human-access model

`infiquetra_aws_infra/sso_stack.py` now defines four optional group assignment parameters. Empty defaults keep deployments safe while the real Identity Center group IDs are created or verified.

| Parameter | Permission set | Target account | Purpose |
|---|---|---|---|
| `InfiquetraAdminsGroupId` | `CoreAdministrator` | `645166163764` management | Manage organization, SSO, and foundation stacks |
| `CamppsDevelopersGroupId` | `CAMPPSDeveloper` | `477152411873` campps-nonprod | Day-to-day nonprod development and debugging |
| `CamppsProdReadOnlyGroupId` | `ReadOnlyAccess` | `431643435299` campps-prod | Production inspection without write access |
| `CamppsProdBreakGlassAdminsGroupId` | `CAMPPSProductionBreakGlassAdministrator` | `431643435299` campps-prod | Emergency production changes only |

The developer group also has a conditional staging assignment to the same permission set.
In either account, developers can discover stacks, tables and log groups, read metrics,
inspect named CAMPPS resources, and query Lambda and API Gateway logs in the two
supported regions (`us-east-1` and `us-west-2`). Use the service repository's
deployment workflow to release changes. Privileged Identity Access operations
require a separate operator or administrator session.

The intended migration path is: create or verify the groups, deploy these parameters, test each profile, then remove the direct legacy `AdministratorAccess` assignments. Do not remove the legacy assignments first.

## WorkOS federation for AWS sign-in (not enabled)

The identity source is still the AWS-managed Identity Store. The goal is one
WorkOS passkey sign-in for AWS access, federated into
`ssoins-7223f05fc9da6e24`.

**Do not change the identity source until SAML 2.0 and SCIM are both verified.**
Identity Center takes an external identity provider over SAML 2.0 and takes
users and groups over SCIM. WorkOS Connect is OAuth/OIDC, not SAML, so it cannot
be used for this. Whether WorkOS can act as the SAML 2.0 identity provider and
send SCIM provisioning to Identity Center has not been verified.

`SSOStack` only records public values, each as an optional parameter that
defaults to empty. An output appears once its value is supplied.
CloudFormation cannot change the identity source.

| Parameter | Output | Value |
|---|---|---|
| `WorkOsSamlIdpIssuerUrl` | `WorkOsSamlIssuer` | SAML identity provider issuer URL |
| `WorkOsSamlIdpSignInUrl` | `WorkOsSamlSignInUrl` | SAML sign-in URL |
| `IdentityCenterScimEndpointUrl` | `WorkOsScimTargetEndpoint` | Identity Center SCIM endpoint |

The SCIM access token and the SAML certificate are never stack parameters or
outputs. The main-branch deploy passes no parameters, so supplying a value takes
a manual `cdk deploy InfiquetraSSOStack --parameters ...`.

Before a cutover, also confirm that a user provisioned over SCIM matches each
existing assignment. Assignments refer to Identity Store user and group IDs,
including the two fixed IDs in `sso_stack.py`, and those IDs can change with the
identity source. Keep a tested way back into the management account.

`BillingManager` keeps its `PT12H` session. Shortening it to the `1h` to `8h`
target for role sessions is deferred.

## Home Lab edge: Route 53 through IAM Roles Anywhere

`HomeLabDnsStack` (management account) lets the two DNS services on `redis-bus`
use one-hour credentials from a step-ca client certificate. Both certificates
carry OU `homelab-edge`.

| Role | Certificate CN | May change |
|---|---|---|
| `HomeLabRoute53DdnsRolesAnywhereRole` | `ddns.redis-bus.infiquetra.com` | UPSERT the `webhooks.infiquetra.com` A record |
| `HomeLabWebhookCertbotRolesAnywhereRole` | `acme.redis-bus.infiquetra.com` | UPSERT and DELETE the `_acme-challenge.webhooks.infiquetra.com` TXT record |

The IAM users `home-lab-route53-ddns` and `letsencrypt-route53` keep their
policies until both services have moved.

The main-branch workflow does not deploy this stack. Deploy it by hand, passing
the public step-ca certificates:

```bash
uv run python tools/locked_cdk.py deploy InfiquetraHomeLabDnsStack \
  --parameters PublicHostedZoneId=<infiquetra.com zone ID> \
  --parameters "TrustAnchorCertificateBundle=$(cat step-ca-root.pem)"
```

Without the bundle the stack creates no trust anchor, profile or role. Later
deploys reuse the stored value. Passing an empty value removes those resources.
The `TrustAnchorArn`, `ProfileArn` and two role ARN outputs are what the hosts
need.

## CI/CD identity — GitHub OIDC roles

This is a separate IAM-level identity (not an SSO permission set) used by GitHub Actions to deploy.

| Field | Value |
|---|---|
| Role name | `infiquetra-aws-infra-gha-role` |
| Role ARN | `arn:aws:iam::645166163764:role/infiquetra-aws-infra-gha-role` |
| Created | 2025-09-18 |
| Max session duration | 12h (`MaxSessionDuration: 43200s`) |
| Trust principal | `arn:aws:iam::645166163764:oidc-provider/token.actions.githubusercontent.com` |
| Trust action | `sts:AssumeRoleWithWebIdentity` |
| Trust audience claim | `sts.amazonaws.com` (default for `aws-actions/configure-aws-credentials`) |
| Trust subject claim | CDK target: `repo:infiquetra/infiquetra-aws-infra:ref:refs/heads/main` (StringEquals) |
| OIDC provider | `arn:aws:iam::645166163764:oidc-provider/token.actions.githubusercontent.com` |

### Management trust policy target

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Federated": "arn:aws:iam::645166163764:oidc-provider/token.actions.githubusercontent.com"},
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {
      "StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": "repo:infiquetra/infiquetra-aws-infra:ref:refs/heads/main"
      }
    }
  }]
}
```

This role is for the foundation repository only. CAMPPS service repositories must not reuse it.

### Attached managed policy target

The bootstrap app now attaches one customer-managed policy to the management deploy role:

| Policy | Purpose |
|---|---|
| `infiquetra-aws-infra-gha-cdk-policy` | Scoped CDK deployment permissions for the foundation stacks and bootstrap stack |

The old broad workload policies were intentionally removed from the CDK target. Application repositories get separate workload-account roles instead.

### CAMPPS workload deploy roles

`app_campps_bootstrap.py` defines deploy-role stacks for the CAMPPS workload accounts:

| Stack | Account | GitHub environment | Role pattern |
|---|---|---|---|
| `CamppsNonProdDeployRolesStack` | `477152411873` campps-nonprod | `nonprod` | `campps-<service>-nonprod-gha-deploy-role` |
| `CamppsProductionDeployRolesStack` | `431643435299` campps-prod | `production` | `campps-<service>-production-gha-deploy-role` |

Each deployable service is registered in `infiquetra_aws_infra/campps_service_registry.py`. The active registry covers existing service repositories: `infiquetra/campps-platform`, `infiquetra/campps-contracts`, and `infiquetra/campps-identity-access`. The missing tenant setup repo is intentionally deferred until it exists. Each active service creates `campps-<service>-<environment>-gha-deploy-role` and `campps-<service>-<environment>-gha-deploy-policy`.

Trust is exact to the repository and GitHub environment:

```text
repo:infiquetra/<service-repo>:environment:<nonprod-or-production>
```

The workload deploy policy excludes management-plane services such as Organizations, SSO Admin, SSO, and IdentityStore. It is scoped to serverless app resources named with `campps-<service>-<environment>-*`, CDK asset buckets in the workload account, and app IAM roles/policies under `campps-<service>-<environment>-app-*`. App roles must be created with the per-service permissions boundary `campps-<service>-<environment>-permissions-boundary` before they can be passed to Lambda, API Gateway, EventBridge, or CloudFormation.

## How identities flow into AWS API calls

```mermaid
flowchart LR
    subgraph local["Local developer (jefcox)"]
        cli[aws CLI<br/>profile=infiquetra-root]
    end
    subgraph idc["AWS Identity Center"]
        portal[SSO portal<br/>8h session]
        psadmin[AdministratorAccess<br/>PT12H legacy]
    end
    subgraph gha["GitHub Actions runner"]
        wf[deploy-infrastructure.yml]
        oidc[OIDC token<br/>aud=sts.amazonaws.com<br/>sub=repo:infiquetra/...]
    end
    subgraph aws["AWS account 645166163764"]
        provider[OIDC provider<br/>token.actions.<br/>githubusercontent.com]
        role[infiquetra-aws-infra-<br/>gha-role]
        api[(AWS APIs<br/>CloudFormation,<br/>Organizations, IAM, ...)]
    end

    cli -->|aws sso login| portal
    portal -->|GetRoleCredentials| psadmin
    psadmin -->|STS creds<br/>1-12h| cli
    cli -->|signed API calls| api

    wf -->|request token| oidc
    oidc -->|present| provider
    provider -->|trust check| role
    role -->|AssumeRoleWithWebIdentity| wf
    wf -->|signed API calls| api
```

## Reference: how to inspect live identity state

```bash
# All permission sets with session durations
INSTANCE=arn:aws:sso:::instance/ssoins-7223f05fc9da6e24
aws sso-admin list-permission-sets --instance-arn "$INSTANCE" --profile infiquetra-root \
  | jq -r '.PermissionSets[]' \
  | xargs -I{} aws sso-admin describe-permission-set \
      --instance-arn "$INSTANCE" --permission-set-arn {} --profile infiquetra-root \
      --query 'PermissionSet.{Name:Name,Session:SessionDuration}' --output table

# Assignments for a specific permission set on a specific account
aws sso-admin list-account-assignments \
  --instance-arn "$INSTANCE" \
  --account-id 645166163764 \
  --permission-set-arn arn:aws:sso:::permissionSet/ssoins-7223f05fc9da6e24/ps-4908f02414180aa1 \
  --profile infiquetra-root

# GHA role trust policy
aws iam get-role --role-name infiquetra-aws-infra-gha-role \
  --profile infiquetra-root --query 'Role.AssumeRolePolicyDocument'
```

## team-hermod QA identity (CAMPPSQAReadOnly)

A dedicated Identity Center user for the team-hermod QA agents, assigned **only** to
`campps-nonprod` (`477152411873`) through a group. Credentials are short-lived SSO
role credentials (`PT4H`) obtained via the device-code flow, exactly like human users.

`PT4H` (raised from `PT1H` on 2026-10-13) is long enough for a full QA pilot run
without re-approving a device code mid-run, and still shorter than the human tiers.
The QA box logs in per test run and logs out when the run ends, so the credentials
expire within four hours even if the logout step never runs.

The only data-read exception is the QA mail bucket
`infiquetra-campps-qa-mail-477152411873` (`s3:GetObject` + `s3:ListBucket`). The
`s3:GetObject*` deny uses `NotResource` for that bucket's objects. See
[08-qa-inbound-mail.md](08-qa-inbound-mail.md).

Account scoping comes from the assignment, not a policy condition. Expand permissions
per test need with narrowly scoped inline statements (and remove the matching deny).

### Manual steps (users and groups are not managed in CDK)

1. Identity Center console → Groups → create `team-hermod-qa`; copy the group ID.
2. Users → create `team-hermod-qa` with an email you control (a plus-alias is fine).
   Accept the invite, set a password, and register MFA (passkey or authenticator).
3. Add the user to the `team-hermod-qa` group.
4. The assignment `CamppsQaNonprodAssignment` (`CAMPPSQAReadOnly` → group
   `5458e4b8-2051-700c-0959-b2b12771a084` on `477152411873` only) is hard-coded in
   `sso_stack.py` (`CAMPPS_QA_GROUP_ID`), not a stack parameter, so the automatic
   main-branch deploy creates and keeps it. No manual deploy is needed.

> Why not a parameter: `cdk deploy` reuses a stack's previously stored parameter
> values unless they are passed explicitly, so changing a parameter default in code
> never reaches an existing stack through CI (this is why #172 had no effect).
