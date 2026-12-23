# LEARNINGS

## 2026-12-23 — Match IAM stack families to the names CDK apps really emit

**Evidence.** Issue #205. `CAMPPS_NONPROD` and `CALIBER_NONPROD` in the
[workstation stack](../../infiquetra_aws_infra/workstation_nonprod_rolesanywhere_stack.py)
approved only `Campps*`, `CAMPPS*` and `Caliber*`, while the CDK apps emit
lowercase names such as `campps-registration-nonprod` and
`caliber-nonprod-us-east-1`. The
[deploy lease tool](../../tools/nonprod_deploy_lease.py) had the same gap. The
[stack tests](../../tests/unit/test_workstation_nonprod_rolesanywhere_stack.py)
and [lease tests](../../tests/unit/test_nonprod_deploy_lease.py) cover both.

**Mechanism.** IAM matches stack ARNs with case, so `Campps*` never covers
`campps-*`. Adding the lowercase family also admits the `campps-platform`
foundation: the IAM baseline, two stacks with GitHub OIDC roles, and the
account's API Gateway logging role. Those four stacks joined the explicit deny
and the lease tool's local refusal. Caliber has no CodeArtifact repository.
Leaving out the allow statements is not enough there, because a resource policy
can grant access by itself, so each Caliber workstation role and the permissions
boundary deny `codeartifact:*`. The new test file is listed in the foundation
workflow's `paths-ignore`, because one unlisted file in a merge starts a
management-account deployment.

**Generalizable rule.** Copy stack-name patterns from synthesized names, not
from class names. When a pattern widens, list the identity stacks it newly
admits and deny them in the same change. Check the exact file list of a pull
request against every push-triggered deploy workflow.

## 2026-12-15 — Grant SES its SNS publish yourself, and check what ignored files export

**Evidence.** In aws-cdk-lib 2.207.0, the `bind()` of `aws_ses_actions.S3`
(`aws-ses-actions/lib/s3.js`) adds an SES `s3:PutObject` bucket statement. It
passes `topic` through only as `topicArn`, with no SNS topic policy.
`CamppsQaMailStack` therefore adds `AllowSESPublishFromQaReceiptRule` itself
([stack](../../infiquetra_aws_infra/campps_qa_mail_stack.py),
[test](../../tests/unit/test_campps_qa_mail_stack.py)). Separately,
`sso_stack.py` imports four constants from `campps_qa_mail_stack.py`, a file
`deploy-infrastructure.yml` now ignores. `test_sso_shared_constants_are_pinned`
pins them.

**Mechanism.** CDK adds the resource permission for the resource it treats as
the action's target, the bucket. It does not add one for the optional
notification topic. Without the statement, SES would save the message but fail
to publish. A `paths-ignore` entry stops a workflow from running when the file
changes. Stacks that import the file still pick up the change at their next
deployment, whenever that is.

**Generalizable rule.** When a CDK construct takes an optional secondary
resource, read its `bind()` to see which permissions it creates. Before adding
a file to `paths-ignore`, check whether a deployed stack imports it, and pin
what it imports.

## 2026-12-02 — Record product sign-in and deployment identities separately

**Evidence.** The [access runbook](../ops/02-identity-and-access.md) records
the retirement of the nonproduction Cognito test pools. The
[identity stack tests](../../tests/unit/test_sso_stack.py) check the
source-managed roles and the GitHub repository subjects allowed to assume them.

**Mechanism.** Removing a test identity pool can leave its roles and attached
permissions in the account. The deployment role inventory comes from the
service registry. Product sign-in through WorkOS AuthKit requires no entry
in that inventory.

**Generalizable rule.** When retiring an identity provider, check both the
provider's resources and the permissions on the roles it used.

## 2026-11-23 — Verify immutable GitHub subjects at the repository

**Evidence.** For issue #194, GitHub's repository OpenID Connect settings
returned `use_default: true` and `use_immutable_subject: false` for
`infiquetra/infiquetra-sdlc`. The role tests verify that both trust policies
require a subject containing the numeric owner and repository IDs.

**Mechanism.** The repository's immutable subject setting controls whether
GitHub emits those IDs in its default subject. Offline template checks verify
the policy conditions. The token GitHub issues depends on the repository
configuration.

**Generalizable rule.** Verify the repository's immutable subject setting and
test role assumption with a real workflow before cutting over publishing.

## 2026-11-09 — Deploy permissions do not imply runtime proof permissions

The main-only platform-fee proof reads two Stripe test secrets and exercises the payments table in process; the parent-data-rights proof reads the shared account store, its nested WorkOS key, and three service tables. Their GHA deploy roles had infrastructure management permissions but lacked those runtime reads. Nonprod-only managed policies now grant explicit secret ARNs with six-character suffixes, named tables, and DynamoDB-mediated KMS access constrained by the platform PII alias and table encryption context. Lambda application boundaries and other environments remain unchanged. The guarded plan/apply workflow now accepts exactly these two policy additions and their existing role attachments.

## 2026-10-28

### Restrict role-template numbers when SDK parsing loses precision

**Evidence.** JSON decimal literals such as `0.10000000000000001` and `0.1`
can become the same binary float before the template guard runs; botocore
also decodes the CloudFormation response this way. The reviewed role template
contains integer numbers only.
**Fix.** Refuse all floats at the shared template boundary, including SDK
mapping values and underflow to zero. This deployment path supports integer
numbers only; a future fractional template requires a separately reviewed
parsing design. Integer, boolean, object-order and full-template checks remain.
**Validation.** Twelve raw-JSON and SDK-decoded precision controls fail before
the restriction and pass afterward. No IAM policies or AWS API calls change.

### Template guards must distinguish JSON booleans from numbers

**Evidence.** Python treats `True == 1` and `False == 0`, so ordinary
dictionary equality let those substitutions pass in the allowed-change,
change-set receipt, and post-apply template checks. It also treated a missing
resource key like an added resource whose value was null.
**Fix.** Compare normalized templates as canonical JSON, which keeps boolean
and number representations distinct while ignoring object key order. Reject
non-string object keys, duplicate JSON keys and non-JSON values at the
template boundary; preserve list order and every allowed resource check.
**Validation.** Both directions of boolean/number substitutions are refused
in each guard, including metadata and attachment comparisons. Reordered objects
still pass, and missing-versus-null resources and invalid JSON are refused.

### Normalize SDK template mappings at the JSON boundary

**Evidence.** Nonproduction plan run 40690865837 reached the change-set
template comparison but rejected templates whose canonical JSON was equal.
The deployed metadata was an `OrderedDict`; copying it into the proposal made
its equality sensitive to the different key order of the canonical upload.
**Fix.** Normalize decoded template mappings recursively to ordinary dicts at
the API boundary. Preserve every key, value, and array order; retain the full
template comparison and all change-set and role guards.
**Validation.** The ordered-metadata plan and apply regression failed before
the fix and passes after it; scalar, key, and array-order mutations still fail.

### Change-set description does not report its execution role

**Evidence.** The pinned botocore 1.39.13 `DescribeChangeSet` response model
and the AWS API documentation omit `RoleARN`; `CreateChangeSet` accepts it,
and `DescribeStacks` reports the stack's role. A model-validated Stubber plan
passes with the actual response shape and checks the exact creation role.
**Mechanism.** Do not require an unsupported response field or claim it was
verified there. The plan checks the live stack role, supplies that exact role
to creation under the session-policy role condition, and binds the created ID
to the reviewed receipt. Apply rechecks the live stack role before execution.
If a future SDK exposes a role in the description, reject a conflicting value.
**Validation.** Offline controls reject a changed live role and a conflicting
future response; the pinned model cannot expose an unmodeled response member.

### Change-set inspection can require a stack-scoped read

**Evidence.** Nonproduction plan run 40688796005 created the intended change
set but its `DescribeChangeSet` waiter was denied even with both approved name
and ARN condition forms. The denial did not expose the service's condition
context; the change set was not executed.
**Mechanism.** The read must not depend on an unverified condition value. Allow
`DescribeChangeSet` only on the exact nonproduction stack, while keeping the
existing name and ARN conditions on execution and all creation restrictions.
The receipt guard verifies the exact prefixed name, stack, revision, template,
resource changes, and reviewed digest before execution.
**Validation.** Offline controls allow the exact-stack read with absent or
unexpected condition context, deny other stacks, accounts, and regions, and
retain negative controls for execution and the four-resource receipt guard.
The corrected plan and the execution permission still need live CI evidence.

### A change-set condition may need both name and ARN representations

**Evidence.** Nonproduction plan run 40686904101 successfully chained into
the target role and created a change set, then its `DescribeChangeSet` waiter
was denied on the exact target stack by the session policy. The pinned SDK
waiter sends the approved simple name and stack; its service model also accepts
a change-set ARN for describe and execute. AWS service authorization metadata
lists the stack resource and `cloudformation:ChangeSetName` condition for both.
**Mechanism.** The observed denial does not reveal the actual IAM condition
value. A service-resolved change-set ARN is one plausible representation that
the original simple-name-only condition cannot match.
**Fix.** Accept the existing CI name prefix as either a simple name or a
change-set ARN in the exact nonproduction account and region, only for describe
and execute. The stack resource, create conditions and reviewed change-set
guards remain unchanged.
**Validation.** Offline policy controls test both forms and refuse other names,
accounts, regions and stacks. Pinned botocore waiter and execute calls are
stubbed against both API forms. A corrected nonproduction plan is still needed
to establish the live condition value and whether this change resolves denial.

### A role-chaining action validates the source account before assumption

**Evidence.** Nonproduction plan run 40683700693 stopped before synthesis or
deployment: the pinned AWS credential action checked the management source
account against a target-only allowed-account list and refused the chain. The
temporary grant was subsequently restored by cleanup run 40683951413.
**Mechanism.** In `role-chaining` mode, the action validates existing source
credentials before it calls `AssumeRole`. Its account allowlist is not an
assertion that the eventual credentials belong to the destination role.
**Fix.** Admit only the known management and nonproduction accounts at that
precheck. Immediately after chaining, verify the exact nonproduction account,
assumed role and region before synthesis; reuse the same identity guard for
the later stack check. Session policies, the four-resource change-set guard,
and temporary-grant activation and cleanup are unchanged.
**Validation.** A bounded stand-in reproduces the target-only precheck failure
and accepts the two required accounts. Unit controls reject management,
wrong roles and wrong regions before any resource API, and assert workflow
ordering and management-foundation trigger exclusions.

### A temporary policy exception needs a recovery receipt before activation

**Evidence.** Read-only simulation showed the existing infrastructure GitHub
role can version its own managed policy but cannot call `ListEntitiesForPolicy`.
The live policy reports one attachment and zero boundary uses, while the role
lists that exact policy. Simulating an added nonproduction assume statement
allowed the expected session before its UTC expiry and denied it afterward.

**Mechanism.** The policy attachment count plus the role's attached-policy
inventory proves the sole attachment without a broader list grant. IAM has no
conditional policy-version write, and an accepted write can outlive a failed CI
runner. A receipt uploaded before activation lets cleanup identify the precise
temporary version and restore the original. Expiring the permission prevents new
assumptions; sessions already issued can last until their own expiration.

**Generalizable rule.** Pin and review the original version and candidate, bound
the exception with AWS time, record recovery evidence before the write, and
fail cleanup closed if the policy or attachment inventory changed.

### A trusted cross-account role still needs a caller grant

**Evidence.** The nonproduction `org-admin` role trusts the management account,
but read-only IAM simulation returned `implicitDeny` when the infrastructure
GitHub role attempted `sts:AssumeRole`. A proposed grant scoped to that exact
role and a CI session-name prefix simulated as allowed; other roles and session
names remained denied. No grant was applied.
**Mechanism.** Cross-account role assumption requires both the target trust and
the caller's identity policy. The nonproduction stack's deployed CDK metadata
also had a different analytics value from the current synthesis, adding a fifth
template difference outside the four intended role-policy resources.
**Generalizable rule.** Check both sides of an existing role chain before
designing a new one. For a bounded change set, compare the deployed template,
preserve analytics-only CDK metadata explicitly, and review the resulting exact
resource changes and template digest before execution.

## 2026-09-30

### A substring of an Fn::Join ARN does not pin the resource list

**Evidence.** On `feat/web-app-live-test-role` at `ab93be227ab747aa23d30db86668e39b9efff4c9`, `test_web_app_live_test_policy_statements` checked founder, create, query, and invoke resources with `pattern in str(Resource)`. Adding `campps/web-app/e2e/*` to `LiveTestFounderSecretCreate`, changing the query table to `campps-identity-access-nonprod*`, and changing the Lambda name to `campps-registration-nonprod-expiry-sweep*` all still passed. `test_web_app_live_test_policy_has_no_dangerous_grants` read only the named managed policy, so `role.add_to_policy` with `secretsmanager:DeleteSecret` and `iam:*` was invisible.
**Mechanism.** `format_arn` becomes `{"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, <suffix>]]}`. One resource is that dict. Two or more are a list of those dicts. The original suffix is still inside the value after a second resource is added or a `*` is appended, so a substring check stays true. In this CDK version, `role.add_to_policy` synthesizes an `AWS::IAM::Policy` whose `Roles` reference the role logical id (`WebAppLiveTestRole` plus its hash). It does not set the CloudFormation `Policies` property on the role. A policy written directly on that property would also be invisible to a test that reads only the named managed policy. Iterating a single `Fn::Join` dict yields the key `Fn::Join`, which hides the ARN.
**Generalizable rule.** Assert `statement["Resource"] ==` the CloudFormation value, the same way a KMS condition is asserted. Also assert the role has no `Policies` property, and that no other IAM policy names that role's logical id.

### Six question marks are the documented grant for a secret that does not exist yet

**Evidence.** AWS Secrets Manager, "Identity-based policies", section "Match secret name" (<https://docs.aws.amazon.com/secretsmanager/latest/userguide/auth-and-access_iam-policies.html>, fetched 2026-09-30): using the wildcard character `??????` grants permissions to a secret that does not yet exist. The same section says `another_secret_name-*` also matches `another_secret_name-<anything-here>a1b2c3`. The CreateSecret example on that page uses `Resource "*"`, which is the broad example. `LiveTestFounderSecretCreate` in `infiquetra_aws_infra/campps_deploy_roles_stack.py` is the only `CreateSecret` in that stack whose resource ends in `-??????`. The deploy role statement `SecretsManagerSecrets` uses `campps/<service>/<environment>/*`.
**Mechanism.** The six-character ARN suffix does not exist until the secret is created. `??????` matches those six characters. A path-wide `*` is a different grant: every secret under that prefix.
**Generalizable rule.** For one secret that does not exist yet, grant `name-??????`. Do not copy a path-wide `*` from a statement whose job is every secret under a service.

### A numbered Secrets Manager name needs a wildcard before the six-character suffix

**Evidence.** `tool/create_founder_workos_user.py` on campps-web-app `origin/main` (`6554f7f2`) creates `campps/web-app/e2e/founder-<n>` and passes `Tags` to `CreateSecret` (lines 160-166). `ListSecrets` is at line 110. The new grant is `LiveTestFounderSecretCreate` and `LiveTestFounderSecretList` in `campps_deploy_roles_stack.py`.
**Mechanism.** Secrets Manager appends six random characters to the secret name in the ARN, so a fixed name is `name-??????`. The founder number is not fixed, and IAM has no digit class, so the resource is `campps/web-app/e2e/founder-*-??????`. That matches `founder-1-Ab12xy` and `founder-12-Ab12xy` and does not match a secret whose name is just `founder`. `CreateSecret` with `Tags` is authorized as two actions, `secretsmanager:CreateSecret` and `secretsmanager:TagResource`, against that same ARN. `ListSecrets` has no resource type; AWS only accepts `Resource: "*"`.
**Generalizable rule.** Scope a Secrets Manager ARN as `<name>-??????`. When the name itself varies, put the wildcard in the name and keep the six-character suffix. A create that sends tags needs `TagResource` as well. `ListSecrets` cannot be narrowed below `*`.

## 2026-09-25

### Cross-account CDK commands replace the default account environment variable

**Evidence.** The management monitoring stack diff succeeded, but the initial nonprod, staging, and production diffs failed app validation when CDK ran under each workload account's profile. The corrected app's three workload diffs succeeded with an explicit `HEIMDALL_MONITORING_MANAGEMENT_ACCOUNT_ID`.
**Mechanism.** CDK sets `CDK_DEFAULT_ACCOUNT` from the selected credential profile before starting the app, so it cannot also identify a separate management account during a cross-account diff or deploy.
**Fix.** Accept a dedicated management account variable in `app_heimdall_monitoring.py`, with `CDK_DEFAULT_ACCOUNT` as a convenience fallback for management-account synthesis.
**Generalizable rule.** Give a cross-account CDK app explicit inputs for any account that differs from the active credentials.

> **Empirical findings + mechanisms + fixes + validations.** When something turns out to be true that wasn't obvious — about an AWS API behavior, a CDK quirk, a GitHub Actions gotcha, an SCP rejection, a deploy failure mechanism — it goes here. Include the **evidence** (workflow run ID / commit SHA / AWS error code / log excerpt) and the **mechanism** (why it's true), not just the observation.
>
> **Append new entries to the top.** Most-recent first. Format:
>
> ```markdown
> ## YYYY-MM-DD
>
> ### Short descriptive title
>
> **Context.** One paragraph framing the situation (optional).
> **Evidence.** Specific workflow run ID / commit SHA / AWS error code / log excerpt / file:line.
> **Mechanism.** Why it happened — root cause, not just symptoms.
> **Impact.** What it cost — failed deploy, hours debugging, blast radius (optional).
> **Fix.** Concrete action + commit hash or PR #N, OR a QUEUED.md ref if deferred.
> **Validation.** What later run / test proved the fix (if applicable).
> **What surprised.** The thing that wasn't in the original mental model (optional).
> **Generalizable rule.** The lesson stripped of this specific incident — what would I tell a future-me hitting a similar shape?
> **Refs.** Cross-links to DECISIONS / QUEUED / narratives / other LEARNINGS entries (optional).
> ```
>
> Not every entry needs every subheader — small entries can be a paragraph. But the **Generalizable rule** is the highest-value field: without it, future-Claude has to re-derive the lesson from the evidence each time.
>
> If a prior learning is invalidated by new evidence, **update the entry inline AND move the pre-correction version to `ARCHIVE.md` as SUPERSEDED**. Never silently overwrite history.
>
> For long-form companion docs (design walkthroughs, post-incident write-ups, inventory snapshots), see [`narratives/`](narratives/) and link to them from the relevant entry.

---

## 2026-09-18

### Coppa-consent CI OIDC failed because the named read-only role was never minted

**Author.** Developer Five (grok-4.6).
**Context.** Every CI run on campps-coppa-consent since at least 2026-09-08 failed at Configure AWS credentials with "Could not load credentials from any providers", while Deploy nonprod in the same push succeeded.
**Evidence.** CI run 35329852920 (`82d09de`): the action `with:` block had `aws-region` and `audience` but **no `role-to-assume`**. Repo secrets: none. Env secret `AWS_DEPLOY_ROLE_ARN` is nonprod-only. `aws iam list-roles` had no CI-readonly role. Deploy role trust is `sub=repo:infiquetra/campps-coppa-consent:environment:nonprod`.
**Mechanism.** `ci.yml` names `AWS_CI_READONLY_ROLE_ARN` and binds no GitHub Environment (#124). An empty secret is omitted from the action inputs, so the default credential chain runs on a runner with no AWS keys. The deploy role cannot serve that workflow even if the ARN were copied in: CI's OIDC `sub` is `ref:` / `pull_request`, not `environment:nonprod`.
**Fix.** Nonprod-only `campps-coppa-consent-gha-ci-readonly-role` in `CamppsDeployRolesStack` with CodeArtifact `locked_index` consume plus PR/main trust subjects.
**Generalizable rule.** A workflow that assumes a dedicated CI role is not done until the role exists in IAM **and** the repo secret is set. Environment-bound deploy-role trust can never satisfy a no-environment CI job.
**Refs.** DECISIONS 2026-09-18 coppa-consent CI readonly role; coppa-consent#124.

## 2026-09-17

### Web-app #68 principal is a new WorkOS user plus a two-secret GetSecretValue grant

**Author.** Developer Five (grok-4.6).
**Context.** Durable OIDC headless-Chrome for web-app#68 needed a dedicated synthetic nonprod principal. Jeff delegated the previously Jeff-only provisioning on 2026-09-17.
**Evidence.** Created `user_01M2RWY5ET7KJSGD2B877CQ0TB` in client `client_01KRZ8D8FRWBGVTHSJ1CKR2GW1`; password grant HTTP 200; secret `campps/web-app/nonprod/workos-test-user`. Tenant-setup grant pattern is `_create_tenant_setup_e2e_credentials_policy` (bundle plus shared API key).
**Mechanism.** The mint helper reads `api_key_secret_id` from the bundle, so the deploy role must also read `campps/identity-access/nonprod/workos/api-key`. The user-bundle ARN suffix is the six-character Secrets Manager wildcard, same as tenant-setup.
**Fix.** Sibling policy on `campps-web-app-nonprod-gha-deploy-role` only in nonprod.
**Generalizable rule.** A WorkOS test-user bundle is never enough by itself: the pointed-at API-key secret is a second GetSecretValue. Do not reuse tenant-setup or canary principals for a new service's gate.
**Refs.** DECISIONS 2026-09-17 dedicated web-app WorkOS principal; web-app#68.

## 2026-08-20

### An IAM-authed Lambda Function URL needs two actions, not one

**Author.** claude (opus 5)

**Evidence.** `campps-platform-nonprod-gha-deploy-role` was granted
`lambda:InvokeFunctionUrl` on the canary function and `simulate-principal-policy` returned `allowed`.
The SigV4 GET against the Function URL still returned **HTTP 403 Forbidden** — campps-platform deploy
run 32433395232.

**Mechanism.** Invoking a Function URL whose `AuthType` is `AWS_IAM` requires **both**
`lambda:InvokeFunctionUrl`, which authorises the URL, and `lambda:InvokeFunction`, which performs the
invocation. The canary function's resource policy emits both — that is what CDK's `grantInvokeUrl()`
writes — but only for the canary's own deploy role. Simulating `lambda:InvokeFunction` with the runtime
context key `lambda:InvokedViaFunctionUrl=true` separates the roles exactly: the canary role is
`allowed`, the platform role `implicitDeny`.

**Fix.** A second statement on the same managed policy granting `lambda:InvokeFunction` on the same
single function ARN, conditioned on `lambda:InvokedViaFunctionUrl=true` so the grant does not extend to
a direct invoke.

**Generalizable rule.** `simulate-principal-policy` evaluates only identity policies unless you pass
`--resource-policy`, and it answers the action you asked about — not the action AWS will actually check.
When a call is refused but simulation says `allowed`, the usual cause is a *second* required action you
did not think to ask about, not a `Deny`. Two useful habits follow: read the resource policy of a
working principal and copy its action set rather than reasoning about which single action "should" be
enough, and never treat a run under an administrator identity as evidence that a narrowly-scoped role
will succeed — `lambda:*` masks exactly this class of gap.

## 2026-08-20

### The canary Function URL resource policy names the canary deploy role, not platform's

**Evidence.** Live, account `477152411873`, 2026-08-20.
`aws lambda get-policy --function-name campps-e2e-canary-nonprod-health`
allows `lambda:InvokeFunctionUrl` and `lambda:InvokeFunction`
(`InvokedViaFunctionUrl=true`) only for
`arn:aws:iam::477152411873:role/campps-e2e-canary-nonprod-gha-deploy-role`.
`aws iam simulate-principal-policy` for
`campps-platform-nonprod-gha-deploy-role` returns `implicitDeny` with empty
`MatchedStatements` for both `cloudformation:DescribeStacks` on
`stack/campps-e2e-canary-nonprod/*` and `lambda:InvokeFunctionUrl` on
`function:campps-e2e-canary-nonprod-health`.
`list-attached-role-policies` on the platform role returns three *managed*
policies (`-gha-data-policy`, `-gha-runtime-policy`, `-gha-deploy-policy`);
`list-role-policies` returns `PolicyNames: []` — there is no inline policy.
The stack `campps-e2e-canary-nonprod` is `UPDATE_COMPLETE` and exports
`HealthUrl`; the function name is the explicit
`campps-e2e-canary-nonprod-health` with `AuthType=AWS_IAM`.

**Mechanism.** Same-account IAM is a union of identity and resource policies,
but only for principals the resource policy names. campps-e2e-canary's
`grant_invoke_url` is wired to its own GitHub deploy role (the post-deploy
HealthUrl probe in that repo). campps-platform's e2e gate runs as a different
principal, so the function resource policy cannot save it. CloudFormation
stack describe has no resource policy that would help either. The test
catches `ClientError` and skips, which is why the gate stays green.

**Fix.** Identity-based grant on the platform nonprod deploy role, as a
standalone optional helper, not a widening of the platform-foundation
profile. Source-only in this change; live effect requires a later
`CamppsNonProdDeployRolesStack` deploy.

**Generalizable rule.** Before treating a Function URL resource policy as
"the invoke grant already exists", read the Principal. A grant to the
service's own deploy role is not a grant to a different repo's deploy role
in the same account. And `list-role-policies` is the inline-policy API —
a managed policy whose name ends in `-gha-deploy-policy` is not inline.

**Refs.** Issue #156; LEARNINGS 2026-06-17 (merge ≠ deploy for these stacks);
DECISIONS 2026-08-20.

## 2026-08-01

### A shared test-user path can bind the wrong authorization identity

**Evidence.** A read-only live preflight found that Tenant Setup's three
configured actor variables consistently identify one active WorkOS-backed
person with a nonprod membership and role grant, but that person is not E2E
Canary's retained test person.

**Mechanism.** The original deploy-role policy assumed the repositories shared
one test user because they shared a proposed secret name. Their authorization
state proves otherwise: the user identifiers and CAMPPS person identifiers are
distinct.

**Fix.** Scope Tenant Setup's deploy role to
`campps/tenant-setup/nonprod/workos-test-user`, while retaining only the exact
Identity Access API-key read it needs to mint tokens.

**Generalizable rule.** Share an identity credential only after verifying that
every consumer expects the same provider subject and application person. A
common secret name is not evidence of a common authorization identity.

### A stored user access token is configuration with a built-in failure date

**Evidence.** Tenant Setup nonprod deploy run `30679686256` deployed the stack
successfully, then every assisted-onboarding request failed authorization. The
GitHub Environment actor-token secrets predated the run, while the canonical
WorkOS test identity can mint a fresh token from Secrets Manager.

**Mechanism.** A WorkOS user access token is intentionally short lived. Storing
one as durable GitHub configuration makes a later deployment deterministically
fail even though AWS deployment and the application revision are healthy.

**Fix.** Give only the Tenant Setup nonprod deploy role read access to its
service-owned test-user bundle and referenced provider key. The repository's live
tests mint and refresh tokens in process and never publish credential values to
GitHub Actions environment files or logs.

**Generalizable rule.** Store durable credential inputs behind a narrowly
scoped runtime identity; mint short-lived bearer tokens at the moment of use.

## 2026-07-17

### A `stack/<prefix>-*/*` ARN pattern excludes the exact-named base stack — and CDK deploys mask the gap

**Context.** CAMPPS service repos name their base CloudFormation stack exactly `campps-<service>-<env>`
(no component suffix). Both `CloudFormationDeployments` statements in `campps_deploy_roles_stack.py`
scoped stack ARNs to `stack/campps-<service>-<env>-*/*` only — the `-*` requires at least one character
after the hyphen, so the base stack never matched.

**Evidence.** `campps-coppa-consent` deploy-nonprod run
[29560099118](https://github.com/infiquetra/campps-coppa-consent/actions/runs/29560099118): four prior
CDK deploys succeeded, then the "Export deployed endpoint" step failed `AccessDenied` on
`cloudformation:DescribeStacks` for `stack/campps-coppa-consent-nonprod/...`. Fixed in PR
[#145](https://github.com/infiquetra/infiquetra-aws-infra/pull/145) (`2ee8b9d`);
`CamppsNonProdDeployRolesStack` deployed `UPDATE_COMPLETE` in 55.7s with a purely additive diff;
`iam simulate-principal-policy` then returned `allowed` for both coppa-consent and registration roles
on their exact base-stack ARNs (registration carried the identical latent gap, unexercised only because
its workflow had no endpoint-export step yet).

**Mechanism.** Two credential paths hit the same policy differently: `cdk deploy` assumes the
`cdk-hnb659fds-*` bootstrap roles (their own permissions), so the GHA role's CloudFormation scope is
never exercised during a deploy — but any *direct* CLI call in a workflow step (`aws cloudformation
describe-stacks`) runs as the GHA role itself and needs the stack ARN to match. The suffixed wildcard
silently excluded the one stack every service actually creates.

**Fix.** Added the exact `stack/<prefix>/*` ARN alongside the suffixed pattern in both the shared
`_cloudformation_baseline_statements` and the serverless-api deploy policy. Deployed via the
`app_campps_bootstrap.py` path (per the 2026-06-17 rule below — the foundation workflow never applies
workload role changes; this entry is a second recurrence of that trap).

**Generalizable rule.** When scoping IAM to CloudFormation stacks, always grant both `stack/<name>/*`
and `stack/<name>-*/*` — a hyphenated wildcard is not a prefix match. And treat "CDK deploy succeeds"
as zero evidence that the deploy role can read the stack directly: bootstrap-role assumption and
direct-call authorization are separate paths through the same policy.

## 2026-06-20

### Registry-driven OIDC role minting is purely additive; provisioned-with-trust ≠ assume-proven

**Context.** C0.3 registered 6 new CAMPPS backend services + `campps-web-app` in
`CAMPPS_SERVICE_REPOSITORIES`, letting the registry-driven `CamppsDeployRolesStack` auto-mint a
per-service, per-env OIDC deploy role + managed policies + permissions boundary for each. The roles were
applied to nonprod (`477152411873`) via the privileged `app_campps_bootstrap.py` path.

**Evidence.** PR [#137](https://github.com/infiquetra/infiquetra-aws-infra/pull/137) (`0a69c19`).
`cdk deploy CamppsNonProdDeployRolesStack` → `UPDATE_COMPLETE` in 81.8s with a **40-resource additive
diff (0 modify, 0 delete)**. R5 verified live via `aws iam get-role` — all 7 new roles
(`campps-{coppa-consent,registration,payments,health-forms,activities-achievements,staff-management,web-app}-nonprod-gha-deploy-role`)
exist with trust subject `repo:infiquetra/campps-<svc>:environment:nonprod`, aud `sts.amazonaws.com`. A
5-lens adversarial code review (0 P0/P1/P2) empirically confirmed the web-app least-privilege scope (S3
`campps-web-app-nonprod-*` + CloudFront only, zero backend grants) and that the unknown-profile
`ValueError` fires at synth time.

**Mechanism.** Each registry entry maps to a fresh, independently-named IAM construct set; expanding the
registry only *creates* resources for the new entries and never re-shapes the existing ones, so a
registry-expansion CloudFormation diff is bounded to creation. That makes the blast radius of adding a
service near-zero for already-deployed services — the failure mode of an additive deploy is "new role
missing/mis-trusted", never "existing role mutated".

**What surprised.** Closing #134/#135 felt like end-to-end completion, but it is **not**: a deploy role
existing with the correct env-scoped trust policy proves *provisioning*, not that a live GitHub Actions
job can actually assume it. The 6 new repos are bare scaffolds with no deploy workflow to mint an OIDC
token, so the live-assume leg is unproven until each service's first real deploy (the C0.3-S5 E2E).

**Generalizable rule.** Treat OIDC deploy-role delivery as two distinct gates: (1) *provisioned +
trust-correct* — verifiable now from `iam get-role`; (2) *assume-proven* — only verifiable when a real
workflow in the trusted repo/environment exchanges a token. Never report (1) as if it were (2). And prefer
registry-driven minting for fan-out role provisioning precisely because its diffs stay additive — the
review burden is "are the new entries scoped right", not "did this perturb the 4 live roles".

**Refs.** DECISIONS 2026-06-20 (C0.3); recurrence of LEARNINGS 2026-06-17 (workload deploy-role stack is
outside CD — see QUEUED "Wire the CAMPPS bootstrap app into a guarded CD path").

## 2026-06-17

### CAMPPS service role policy fixes require the workload deploy-role stack

**Context.** While unblocking CAMPPS C0.1 nonprod service deploys, the tenant setup and identity access GitHub deploy roles still denied direct reads of the shared platform SSM namespace after the main `infiquetra-aws-infra` workflow had gone green.

**Evidence.** Commit `7fb7915` updated `infiquetra_aws_infra/campps_deploy_roles_stack.py` and `tests/unit/test_campps_deploy_roles_stack.py`. GitHub Actions run `27707444975` completed successfully for `Deploy Infrastructure`, but the live tenant setup data policy remained `v1` and `iam simulate-principal-policy` still returned `implicitDeny` for `ssm:GetParametersByPath` on `arn:aws:ssm:us-east-1:477152411873:parameter/campps/platform/nonprod*`. A direct CloudFormation deploy of `CamppsNonProdDeployRolesStack` then completed `UPDATE_COMPLETE` at `2026-06-17T17:31:09.999000+00:00`, changed `campps-tenant-setup-nonprod-gha-data-policy` to `v2`, and simulation returned `allowed` for both tenant setup and identity access on `GetParameter`, `GetParameters`, and `GetParametersByPath` for the shared platform namespace.

**Mechanism.** The default foundation workflow deploys `app.py` management-account stacks (`InfiquetraOrganizationStack`, `InfiquetraSSOStack`) only. CAMPPS workload deploy roles are generated by the separate `app_campps_bootstrap.py` entry point, so source changes to those role policies are not applied to `campps-nonprod` until `CamppsNonProdDeployRolesStack` is deployed. The previous platform SSM path-read fix also covered the `platform-foundation` profile only; service repos use the `serverless-api` profile.

**Fix.** Added a serverless shared-platform SSM read grant scoped to `/campps/platform/<env>` and deployed `CamppsNonProdDeployRolesStack` directly with the `campps-nonprod` profile using the CDK bootstrap S3 bucket.

**Validation.** `uv run pytest tests/unit/test_campps_deploy_roles_stack.py -q`, `uv run ruff check infiquetra_aws_infra/campps_deploy_roles_stack.py tests/unit/test_campps_deploy_roles_stack.py`, commit hooks (`ruff`, `ruff format`, `mypy`, `bandit`), GitHub Actions run `27707444975`, CloudFormation `UPDATE_COMPLETE`, and IAM simulation for both `campps-tenant-setup-nonprod-gha-deploy-role` and `campps-identity-access-nonprod-gha-deploy-role`.

**Generalizable rule.** For this repository, a green `Deploy Infrastructure` run proves the management foundation only. Any CAMPPS workload-account deploy-role policy change must be followed by an explicit `app_campps_bootstrap.py` deployment of the relevant workload stack and a live IAM simulation against the generated service role.

## 2026-05-15

### Identity Center permission set names are capped at 32 characters

**Context.** The first `InfiquetraSSOStack` deploy after adding CAMPPS staging tried to create the CAMPPS production break-glass permission set.

**Evidence.** CloudFormation failed `AWS::SSO::PermissionSet` `CamppsProductionBreakGlassAdministratorPermissionSet` with `Model validation failed (#/Name: expected maxLength: 32, actual: 39)`.

**Mechanism.** The CloudFormation logical ID can be descriptive, but the Identity Center `Name` property is the physical permission-set name and must satisfy the service model's 32-character limit.

**Fix.** Renamed the physical permission set to `CAMPPSProdBreakGlassAdmin` and added a unit test that asserts every synthesized `AWS::SSO::PermissionSet` name is 32 characters or shorter.

**Validation.** `uv run pytest tests/unit/test_sso_stack.py -v` passed, then `uv run cdk deploy InfiquetraSSOStack --profile infiquetra-root --require-approval never` completed with stack status `UPDATE_COMPLETE`.

**Generalizable rule.** For AWS resources with human-readable names, add synth-time tests for documented service limits. CloudFormation often validates these only at deploy time, after a changeset has already started.

## 2026-05-02

### `aws organizations list-policies-for-target` returns direct attachments only — never inherited SCPs

**Context.** During the CAMPPS account migration verification (see [ARCHIVE](ARCHIVE.md) entry 2026-05-02), the plan called for `list-policies-for-target --target-id <account-id>` to confirm that the moved accounts had picked up the inherited `BaseSecurityPolicy` (and `NonProductionCostControl` for dev). The post-move call returned only `FullAWSAccess` for both accounts, despite the OU chain clearly having the custom SCPs attached at higher levels.

**Evidence.** Post-move call for `477152411873` (campps-dev, now in `Apps/CAMPPS/NonProd` `ou-f3un-yb8hu7vq`) returned exactly one policy: `p-FullAWSAccess` (AWS-managed). The same call against the parent `ou-f3un-yb8hu7vq` (NonProd) returned `FullAWSAccess` + `NonProductionCostControl` (`p-caqfo4ef`). The grandparent `ou-f3un-srsbk9oh` (Apps) returned `FullAWSAccess` + `BaseSecurityPolicy` (`p-oop3272h`).

**Mechanism.** `list-policies-for-target` is a direct-attachment query, not an effective-policy query. The AWS Organizations API does not expose a single call that returns the resolved/inherited policy set for a given target. The console hides this distinction by walking the parent chain and merging results client-side. SCPs themselves do inherit normally — they are absolutely in effect on the account — but you cannot prove inheritance via this one call.

**Impact.** Zero — the SCPs are working correctly; the issue was only with my verification mental model. Could have caused a false alarm or led to spurious "re-attach" attempts during a post-incident inspection.

**Fix.** Verification approach updated: walk the parent chain manually with `list-parents` + `list-policies-for-target` at each level. Alternative: use `aws iam simulate-principal-policy` against an account principal to test whether a specific action is allowed/denied — but this requires a principal in the target account, which the mgmt account doesn't always have ready access to.

**What surprised.** The console showing "Inherited from Apps" badges next to inherited policies suggests the API has the data — but the only programmatic way to get that view is to walk the chain yourself. There is no `get-effective-policy` or similar.

**Generalizable rule.** When an AWS API returns "less than expected" for a hierarchical resource (Organizations OUs, IAM resource policies, S3 bucket policies with conditions), check whether the call is direct-only or inheritance-aware. The default for AWS list-* APIs is direct-only; effective/resolved views usually require multiple calls plus client-side merge. Don't write a verification step that depends on inheritance being visible at a single point.

**Refs.** [ARCHIVE.md](ARCHIVE.md) 2026-05-02 (CAMPPS account migration) — surfaced during that work. CDK SCP attachment points: `infiquetra_aws_infra/organization_stack.py:180-185` (BaseSecurity → all 4 root OUs) and `:228` (NonProdCostControl → NonProd only).

---

## 2026-04-27

### Amazon WorkSpaces leaves an orphaned Simple AD directory behind when WorkSpaces are deleted, and that directory bills $36/mo indefinitely

**Evidence:** Cost Explorer 90-day breakdown showed `AWS Directory Service` consuming $31–37/mo, dominating recurring spend (~80% of the steady-state $42/mo). `aws ds describe-directories --region us-east-1 --profile infiquetra-root` returned a single Simple AD instance: `d-90677865c8`, name `corp.amazonworkspaces.com`, type `SimpleAD`, size `Small`, `LaunchTime: 2020-05-25`, `SsoEnabled: false`. Cross-checked usage: `aws workspaces describe-workspaces` returned empty, `aws workspaces describe-workspace-directories` returned empty, `aws ec2 describe-instances --filters Name=vpc-id,Values=vpc-088fae61835b3a517` returned empty. The directory had been running unused for ~6 years, accumulating roughly $2,500 of waste.

**Mechanism:** Amazon WorkSpaces requires a directory for user authentication and provisions a Simple AD instance ($0.05/hr = $36/mo Small) when set up via the console wizard if no existing directory is selected. Deleting the WorkSpaces themselves does NOT cascade to the directory — they are independent AWS resources owned by separate services. The directory continues to bill at the hourly Simple AD rate regardless of whether anything is using it. The directory's name (`corp.amazonworkspaces.com`) is a permanent fingerprint of the WorkSpaces-driven creation path. The directory also creates and owns a VPC, 2 subnets in different AZs, an Internet Gateway, route tables, and security groups (`d-XXXXX_controllers`, `d-XXXXX_workspacesMembers`) — all of which become orphaned alongside it.

**Impact:** ~$432/year of pure waste. More importantly, hidden under a service name (Directory Service) that's easy to confuse with Route 53 DNS — neither is what most operators expect when they see "Directory Service" in their cost breakdown.

**Fix:** Deleted the directory via `aws ds delete-directory --directory-id d-90677865c8`. Wait for delete (~5–10 min). The 2 ENIs the directory owned auto-cleaned. The `_controllers` SG auto-deleted; the `_workspacesMembers` SG and the rest of the VPC infrastructure (1 SG, 2 subnets, 1 IGW, 1 non-main route table, the VPC itself) had to be manually torn down in dependency order. Total cleanup time: ~15 minutes once the directory finished deleting.

**Validation:** `aws ds describe-directories` now returns `DirectoryDescriptions: []`. `aws ec2 describe-vpcs --vpc-ids vpc-088fae61835b3a517` returns `InvalidVpcID.NotFound`. Next month's Cost Explorer should show the Directory Service line item drop to $0. April 2026 partial-month already includes ~$31 of spend that won't recur.

**Generalizable rule:** Three lessons:
1. **AWS service names are not always self-explanatory.** "Directory Service" sounds infrastructural; it's actually managed AD. "Route 53" is DNS. They're different bills with different owners.
2. **AWS service deletion rarely cascades.** WorkSpaces → Directory, RDS → snapshots, EC2 → EBS volumes, EC2 → EIPs — in each case the "child" resource keeps billing after the "parent" is gone. When deprovisioning anything, walk the resource graph manually with the relevant `describe-*` calls and clean up downstream artifacts.
3. **Ancient launch times are a tell.** Anything created during the early-experimentation phase of an AWS account (typically the first year) and still running with `SsoEnabled: false` / no recent updates is a high-value audit target. A 2-line cost-anomaly grep ("services with consistent monthly charge despite zero apparent usage") would catch this class of waste systematically.

---

## 2026-04-25

### `SERVICE_CONTROL_POLICY` must be enabled per organization root before SCPs can be created

**Evidence:** Workflow run [24933501603](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24933501603) failed with `AWS::Organizations::Policy | BaseSecuritySCP CREATE_FAILED — "This operation can be performed only for enabled policy types. (Service: Organizations, Status Code: 400, Request ID: 28b75945-824a-4412-af15-5c6e852e1deb)"`. `aws organizations list-roots` showed `PolicyTypes: []` for root `r-f3un`.

**Mechanism:** AWS Organizations supports several policy types (SCP, Tag Policy, Backup Policy, AI Services Opt-Out). Each type must be explicitly enabled per root via `organizations:EnablePolicyType` before any policy of that type can be created or attached. This is an imperative one-time AWS-side step that CDK / CloudFormation cannot manage — there is no `AWS::Organizations::PolicyType` resource.

**Impact:** Even after fixing the SCP document syntax (see prior Principal-field entry), the deploy still failed for a completely unrelated reason. Stack stuck in `ROLLBACK_COMPLETE` requiring manual delete before retry.

**Fix:** Out-of-band CLI: `aws organizations enable-policy-type --root-id r-f3un --policy-type SERVICE_CONTROL_POLICY`. Status transitions `PENDING_ENABLE` → `ENABLED` within seconds.

**Validation:** Workflow run [24933555533](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24933555533) deployed both stacks successfully (`InfiquetraOrganizationStack` + `InfiquetraSSOStack` both `CREATE_COMPLETE`).

**Generalizable rule:** AWS Organizations has imperative org-level configuration steps (policy-type enablement, AWS service trusted-access enablement, all-features mode) that are not represented in CFN/CDK. When introducing a new policy type or trusted service via IaC, check whether a one-time enablement step is required — if so, document it in the deployment runbook because future re-deploys into a fresh org will hit the same wall.

### AWS Service Control Policies forbid the `Principal` element

**Evidence:** Workflow run [24927809223](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24927809223) failed with `AWS::Organizations::Policy | BaseSecuritySCP CREATE_FAILED — "The provided policy document does not meet the requirements of the specified policy type. (Service: Organizations, Status Code: 400)"`. All four statements in `infiquetra_aws_infra/organization_stack.py` had `"Principal": {"AWS": "*"}` — three in `BaseSecurityPolicy`, one in `NonProductionCostControl`.

**Mechanism:** SCPs implicitly apply to every principal in the target accounts; you cannot scope them to a specific principal. AWS Organizations rejects any SCP document containing a `Principal` (or `NotPrincipal`) element. The validation error message does not name the offending element — it just says "doesn't meet requirements", which makes diagnosis non-obvious.

**Impact:** First production deploy after the modular CI/CD refactor failed at the AWS layer. Stack stuck in `ROLLBACK_COMPLETE`. Surfaced only because the prior workflow-startup and venv bugs were resolved enough for the deploy to actually call AWS.

**Fix (PR #7):** Stripped `Principal` from all four SCP statements. Added comments above each policy block explaining the rule.

**Validation:** Local `uv run cdk synth InfiquetraOrganizationStack` rendered both SCPs with zero `Principal` keys (verified by JSON parse of `cdk.out/InfiquetraOrganizationStack.template.json`). `cfn-lint` passed clean. Workflow run [24933555533](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24933555533) deployed without the rejection.

**Generalizable rule:** SCP and IAM identity-policy syntax look nearly identical (both use `Version`, `Statement`, `Effect`, `Action`, `Resource`, `Condition`) but have divergent allowed elements. SCPs forbid `Principal`/`NotPrincipal`; identity policies require `Principal` only when used as resource policies. Copy-pasting from IAM examples is the most likely failure mode. When writing any AWS policy document, look up the per-policy-type element reference, not just the IAM general reference.

### `cdk.json` `app: python3 app.py` runs system Python, not the uv venv

**Evidence:** Workflow run [24927158328](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24927158328) failed in the deploy step with `ModuleNotFoundError: No module named 'aws_cdk'` followed by `python3 app.py: Subprocess exited with error 1`. The reusable deployment workflow was calling bare `cdk deploy InfiquetraOrganizationStack`.

**Mechanism:** When you run `cdk deploy`, the CDK CLI reads `cdk.json` and shells out to whatever the `app` field literally says. Our `cdk.json` has `"app": "python3 app.py"` — that invokes the system `python3`, which has no `aws_cdk` package installed. The CI runner sets up uv and creates a `.venv/`, but `cdk deploy` doesn't activate it; it just calls `python3` from the system PATH.

**Impact:** Every deploy attempt failed at the very first `cdk deploy` invocation. Hidden by the prior workflow-startup bug — only surfaced once that was fixed.

**Fix (PR #5):** Wrapped the `cdk deploy` calls in `reusable-aws-deployment.yml` with `uv run`: `uv run cdk deploy InfiquetraOrganizationStack ...`. This is the same pattern already used by `reusable-cdk-synthesis.yml` (`uv run cdk synth`), so the fix matched existing convention.

**Validation:** Workflow run [24927642584](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24927642584) (the post-merge deploy) reached the CDK steps and `aws_cdk` imported successfully — failure shifted to the subsequent SCP `Principal` issue, confirming this layer was fixed.

**Generalizable rule:** The CDK CLI's `cdk.json:app` field is a literal subprocess command string, not a venv-aware invocation. In CI environments using uv (or any non-default Python interpreter), either (a) wrap `cdk` calls with `uv run` at the workflow boundary, or (b) change `cdk.json:app` to explicitly use the venv — but the workflow-boundary approach keeps `cdk.json` portable for local devs who already have the venv activated.

### Reusable workflow callers must declare ≥ permissions of their callees

**Evidence:** Workflow run [24920573693](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24920573693) ended with `startup_failure` after 1 second on the first push to main following PR #3. No jobs spawned. The reusable `reusable-aws-deployment.yml` declares `id-token: write` and `contents: write` on its `deploy` job, but the caller `deploy-infrastructure.yml` had no `permissions:` block at all.

**Mechanism:** GitHub Actions caps the permissions a reusable workflow can use at whatever the caller's `GITHUB_TOKEN` is granted. Permissions declared inside the reusable workflow are aspirational — they become real only if the caller has elevated its own token to ≥ that scope. Validation happens at workflow compilation time, before any container spins up, which is why the failure was instantaneous and produced no per-job logs.

**Impact:** Every push-to-main deploy died immediately. Hidden during the PR phase because the validation pipeline had its own (correct) permissions block — only the deploy workflow was bare.

**Fix (PR #4):** Added `permissions: contents: read` at the top level of `deploy-infrastructure.yml` (least-privilege baseline for `post-deployment`) and `permissions: { id-token: write, contents: write }` at the `deploy:` job level (Option B, matching the pattern already used in `pull-request-validation.yml`).

**Validation:** Subsequent run [24927158328](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24927158328) progressed past startup, completed AWS OIDC auth, and ran into a different (CDK-side) bug — confirming this layer was fixed.

**Generalizable rule:** When introducing a reusable workflow, audit every caller for matching permissions. The rule of thumb: declare a least-privilege baseline at the caller's top level (typically `contents: read`), then elevate per-job for the specific jobs that call permission-needing reusable workflows. The reusable workflow itself should still declare its needs internally for documentation, but those declarations are not enforcement — the caller's token is.

---
# Heimdall monitoring deployment evidence — 2026-09-25

PR 166 passed every CI job in run `36209871050`. The four separately deployed
Heimdall monitoring stacks reached `CREATE_COMPLETE`, creating read-only roles
without deploying the foundation stacks. Home-lab's first monitoring workflow
run `36210335406` then successfully assumed the management role and three
workload roles, collected account alarm states and a fresh cost observation,
and published the report to Forge. Production reported zero configured alarms
in `us-east-1`, so the dashboard labels its alarm coverage unmonitored.
# 2026-10-28 — CAMPPS role changes need their own CI deploy path

The active `Deploy Infrastructure` workflow targets the management-account
Organization and SSO stacks. It does not deploy `app_campps_bootstrap.py` or
the nonproduction CAMPPS deploy-role stack. The existing guarded
`campps_nonprod_deploy_roles.py` script uses local SSO and allows only one
unrelated policy change. A green foundation deployment therefore cannot
prove that a CAMPPS role change reached AWS; a reviewed nonproduction CI path
and post-deploy role verification are needed when local deployment is excluded.
Also, merging source changes triggers the management-account workflow by
default, so operators must account for that trigger before merging.
