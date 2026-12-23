# DECISIONS

## 2026-12-24 — Give the payments platform-fee live check its own nonprod GitHub role

**Decision.** Mint `campps-payments-nonprod-gha-live-check` from
`CamppsDeployRolesStack`, only for the `payments` service in nonprod
(infiquetra/campps-payments#308). Trust is
`repo:infiquetra/campps-payments:environment:nonprod-live-tests` with audience
`sts.amazonaws.com`, and sessions last one hour; the workflow stops at 45
minutes. Its one policy reads two Stripe test-mode secrets, reads and writes the
seeded Connect test camp's rows in `campps-payments-nonprod`, queries that
camp's keys on `GSI2`, uses the table's key through DynamoDB, and reads
CodeArtifact. `dynamodb:LeadingKeys` limits the rows. `PROCREF#stripe#*` and
`STRIPE_EVENT#evt_fee_*` cannot name the camp, because Stripe ids and the
harness's own event ids key those rows.

**Evidence.** The 11 live scenarios ran offline (moto, a fake Stripe) with every
AWS call checked against the synthesized policy: 1,327 calls, none denied. The
same run under `campps-payments-nonprod-gha-live-check-policy` failed all 11 at
the first checkout, on `dynamodb:ConditionCheckItem`. KMS and CodeArtifact were
not exercised, and the role has not been assumed in AWS.

**Rejected alternatives.** *Reuse the existing live-check policy.* It is attached
to the deploy role, which trusts `environment:nonprod`, not this workflow's
environment. It also lacks `ConditionCheckItem`, the `GSI2` query and
CodeArtifact, and it covers every camp's rows. *Let the deploy role trust
`nonprod-live-tests`.* That would give a test run deploy permissions. *Grant
`events:PutEvents`.* The harness records events in memory
(infiquetra/campps-payments#309).

**Left as is.** The older policy stays on the payments deploy role. The guarded
apply in `tools/nonprod_deploy_roles_ci.py` accepts only the four resources of
the 2026-11-09 change, so it refuses this role until that list is updated.

**Revisit when.** A scenario calls another AWS API or writes a new key family,
the test camp changes, or the first live run is denied a call.

## 2026-12-22 — Short-lived Route 53 credentials for the Home Lab edge, and WorkOS federation readiness

Issue #202. Merging changes to `home_lab_dns_stack.py` or `sso_stack.py` starts
the main-branch foundation deploy against the management account
(`645166163764`), so this change waits for an operator's approval.

**Decision.**

- *Two edge roles, added beside the IAM users.* `HomeLabDnsStack` gains a
  `CERTIFICATE_BUNDLE` trust anchor for the Home Lab step-ca, one profile and
  two one-hour roles. Each role trusts one certificate CN in OU `homelab-edge`
  and only through this trust anchor. `HomeLabRoute53DdnsRolesAnywhereRole`
  (`ddns.redis-bus.infiquetra.com`) may UPSERT the `webhooks.infiquetra.com` A
  record. `HomeLabWebhookCertbotRolesAnywhereRole`
  (`acme.redis-bus.infiquetra.com`) may UPSERT and DELETE the
  `_acme-challenge.webhooks.infiquetra.com` TXT record. Neither may touch the
  legacy `olympus` records. The IAM users, their policies and their keys stay
  until the hosts have moved.
- *Absent keys are refused.* A `ForAllValues` condition is true when the
  request lacks the key, so every such key, in the legacy policies too, now has
  a `Null: false` beside it.
- *Optional certificate bundle.* `TrustAnchorCertificateBundle` defaults to
  empty, and a condition creates the Roles Anywhere resources and outputs only
  when it is supplied. A deploy without it therefore neither fails on a missing
  parameter nor creates an empty trust anchor. The main-branch workflow deploys
  only the Organization and SSO stacks, so an operator deploys this stack and
  passes the bundle by hand.
- *Federation readiness is metadata.* `SSOStack` records the WorkOS SAML issuer
  and sign-in URLs and the Identity Center SCIM endpoint as optional outputs on
  `ssoins-7223f05fc9da6e24`. The parameters accept only a plain `https` URL, so
  a SCIM token or certificate cannot be pasted in. Nothing changes how anyone
  signs in.
- *Verify before cutover.* AWS Identity Center federates through SAML 2.0 and
  provisions through SCIM. WorkOS Connect is OAuth/OIDC, not SAML. Before the
  identity source changes, someone must verify that WorkOS can act as the
  SAML 2.0 identity provider and provision users and groups to Identity Center
  over SCIM. Neither is verified today.
- *12-hour billing session deferred.* `BillingManager` stays at `PT12H`, above
  the `1h` to `8h` target for role sessions. This change does not alter any
  permission set.
- *QA audit trail.* The two team-hermod QA roles now also deny
  `cloudtrail:DeleteTrail` and `cloudtrail:StopLogging`. That stack deploys by
  hand to `campps-nonprod`.

**Rejected alternatives.**

- A required certificate parameter, as `HermodQaNonprodStack` uses: it fails
  any deploy that does not yet have the step-ca root, including one that only
  tightens the legacy policies.
- One shared edge role: a certbot compromise could repoint the public A record,
  and a DDNS compromise could pass DNS-01 and obtain a certificate.
- Removing the IAM users now: the live DDNS updater and certbot still use their
  keys.
- AWS Private CA: a monthly charge for what step-ca already does.
- Using WorkOS Connect for AWS sign-in: it does not speak SAML.

**Revisit when.** Both services on `redis-bus` run on the roles (then delete the
IAM users and keys), SAML 2.0 and SCIM are verified or found unavailable, or the
billing session is reviewed.

## 2026-12-15 — Give team-hermod unattended nonprod QA access through IAM Roles Anywhere

Issue #200 adds `HermodQaNonprodStack` and extends `CamppsQaMailStack`, both in
`app_campps_qa_mail.py`, which deploys manually to `campps-nonprod`
(`477152411873`) only. Both stacks refuse to synthesize for any other account
or region.

**Decision.**

- *Trust.* An IAM Roles Anywhere trust anchor of type `CERTIFICATE_BUNDLE`
  holds the Home Lab step-ca root. Its PEM arrives as the CloudFormation
  parameter `TrustAnchorCertificateBundle`. The parameter's pattern accepts
  certificate blocks only, so a private key cannot be pasted in. One profile
  (`hermod-qa-nonprod`) issues one-hour sessions. Both roles' trust statements
  require `aws:SourceArn` equal to the trust anchor ARN. They also require the
  X.509 subject CN `hermod.infiquetra.com` or `jeffs-mac-mini.infiquetra.com`
  and the subject OU `team-hermod-qa`. Synthesis fails if a CN or the OU is
  missing, not a string (so `None` cannot become `"None"`), empty or
  contains a wildcard, or if the session is outside 15 to 60 minutes.
- *Verifier role.* `HermodQaNonprodVerifierRole` repeats the
  `CAMPPSQAReadOnly` view: `ViewOnlyAccess` plus the same data-plane denies.
  It adds two grants. It may consume `campps-qa-mail-events`, and it may put
  and get objects in the evidence bucket. It may not delete objects anywhere.
- *Cognito seeder.* `HermodQaCognitoSeederRole` may only invoke the Lambda
  `hermod-qa-cognito-seeder`; direct `cognito-idp:*` is denied. The function
  refuses any address outside `qa.infiquetra.com` and any user pool missing
  from `APPROVED_COGNITO_USER_POOL_IDS`. Its IAM grant names exactly those
  pools. The list is empty, so by default the function holds no Cognito
  permission and refuses every request. Approving a pool is a reviewed change
  to that constant.
- *Mail arrival.* The existing SES receipt rule's S3 action now names an SNS
  topic. After SES saves a message to `inbound/`, it publishes a notification
  with the headers, recipients and message ID, but not the body. The topic
  delivers raw messages to `campps-qa-mail-events`: 20-second long polling,
  60-second visibility, one-day retention, and a dead-letter queue after five
  receives.
- *Mail reader.* `get` now returns `otp_codes`, `magic_links` and an
  `extraction` field. Mail it cannot decode falls back to the raw text.
  Everything it returns from a message is marked `untrusted_content`. SES
  accepts messages up to 40 MB, and the synchronous Lambda response limit is
  6 MB, so every step is bounded:
  - It reads at most 1 MiB with a ranged GET, and reports `size` and
    `truncated`.
  - It cuts each body field to 262,144 characters, and caps headers,
    recipients, links and codes.
  - Every scan is linear. Lone-line codes are found by splitting lines, not
    by the earlier `^\s*...$` multiline pattern, which crossed line breaks
    and took 4.5 seconds on 20,000 blank lines, growing quadratically. The
    tag pattern became `<[^<>]*>`, and de-duplication uses dictionaries
    instead of list scans.
  - A body over 2.5 MB is trimmed to its extracted results, then refused
    with 413.
- *Evidence vault.* `infiquetra-qa-artifacts-477152411873` is private,
  TLS-only and versioned, and is retained when the stack is deleted. Objects
  expire after 30 days and old versions after 7. It is write-once: the bucket
  policy denies every principal an object-creating `s3:PutObject` without
  `If-None-Match: *` (S3 returns 412 when a current version exists).
  `s3:ObjectCreationOperation` exempts `CreateMultipartUpload` and
  `UploadPart`, which cannot carry the header. This is the pattern in "Enforce
  conditional writes on Amazon S3 buckets". Uploads must send the header,
  for example boto3 `put_object(..., IfNoneMatch="*")` or
  `aws s3api put-object --if-none-match '*'`. A plain upload without it, or
  any copy into the bucket, gets 403. After expiry, a current version
  becomes a delete marker, and the key can then be written again.
- *Foundation workflow.* `deploy-infrastructure.yml` ignores every file of
  this app. `sso_stack.py` imports four constants from
  `campps_qa_mail_stack.py`, and a test pins them.

**Rationale.** The 4-hour Identity Center session forced an operator sign-in
for each QA run. A certificate bundle trust anchor costs nothing per month.
Neither AWS Private CA nor SES Mail Manager is used, because each carries a
fixed monthly charge. The Cognito admin actions accept only resource-tag IAM
condition keys (Service Authorization Reference, Amazon Cognito User Pools).
No IAM policy can restrict them to one email domain, so the domain check must
run in code. The SNS topic is not KMS encrypted: SES cannot publish to a topic
that uses the AWS managed SNS key, and a customer managed key adds a fixed
monthly cost. The notification carries no message body, but its headers
include the subject. Senders often put the verification code there ("Your
code is 123456"), so the topic and queue are treated as holding codes: the
queue is encrypted, TLS-only and kept for one day. Of the QA identities, only
the verifier role can receive from it; `CAMPPSQAReadOnly` denies
`sqs:ReceiveMessage`.

**Rejected alternatives.**

- *AWS Private CA:* a fixed monthly charge per CA (issue #200 cites $400 per
  month for a general-purpose CA).
- *Committing the root PEM:* home-lab#723 forbids certificates in git.
- *A CDK context file for the PEM:* every synthesis of this shared app would
  then need the file, including mail-stack-only work.
- *An IAM condition on a nonexistent email key:* a condition key the request
  never carries fails closed, so the role would silently deny everything.
- *S3 event notifications:* CDK implements them with a custom-resource
  Lambda that holds `s3:PutBucketNotification` on `*`, and the event carries
  no recipient.
- *Leaving the QA app selected by the foundation workflow:* each merge would
  run a management-account deployment.

**Pre-mortem.**

- If home-lab#723 issues certificates with a different CN or OU, every
  assumption fails with AccessDenied until these constants change.
- `campps-qa-mail-events` is one queue with competing consumers. A consumer
  that releases another persona's message counts toward the five receives, so
  busy runs can send events to the dead-letter queue. The queue is only a
  wake-up signal: the bucket and the reader's `list` remain authoritative.
- The 30-day evidence expiry is a placeholder. The team-hermod journal of
  2026-10-13 lists the evidence bucket's expiry as Jeff's decision.
- The runbook records that the operator retired the nonprod Cognito test
  pools on 2026-11-29, and CAMPPS sign-in uses WorkOS AuthKit. With no
  approved pool, the seeder holds no Cognito permission at all.
- An evidence uploader that does not send `If-None-Match: *` fails with 403.
  Wire the header into team-hermod's upload helper before the first run.

**Revisit when.** home-lab#723 settles the certificate subject. Jeff decides
the evidence retention. The dead-letter queue receives messages during normal
runs. The Cognito seeder is still unused once team-hermod#53 cuts over; remove
it then.

## 2026-11-30 — Require evidence that CAMPPS role changes reached staging and production

Issue #155 uses a read-only promotion gate. Pull requests synthesize the three
workload stacks from `app_campps_bootstrap.py` with account lookups disabled.
On relevant merges to main, **Manage CAMPPS deploy roles** checks for
required reviewers on both GitHub Environments. Each Environment then needs its
own approval on that run before the job can obtain workload credentials. The
job compares the stable stack's original CloudFormation template with the
template from that commit. Only the CDK analytics value may differ. This
checks which template was deployed. Physical resource drift requires a separate
CloudFormation drift inspection.

**Rationale.** The existing nonprod change-set guard allows specific policy
changes in one account. Giving that job authority in two more accounts would
discard its reviewed scope. Operators retain responsibility for reviewing and
applying a change set limited to the named workload stack, staging first.
Missing stacks, unreadable templates, missing approvals and differences leave
the promotion check unsuccessful. After applying a reviewed update, dispatch a
fresh run on current main with the `verify-promotion` phase and approve each
Environment to record the result. The workflow and helper use paths the foundation
workflow already ignores so a promotion-only merge skips management-account
deployment. The nonproduction `plan` and `apply` phases require manual dispatch.

**Prerequisites.** The GitHub Environments API returned zero Environments on
2026-11-30. A repository administrator must create `staging` and `production`,
configure a required reviewer or team on each, and restrict deployment branches
to `main`. In each target account in `us-east-1`, verify the CDK bootstrap
and workload stack exist. Obtain operator authorization before provisioning
the reader role `campps-deploy-roles-promotion-reader`. Its OpenID Connect
trust must allow `sts:AssumeRoleWithWebIdentity` from that account's GitHub
provider, with audience `sts.amazonaws.com` and exact subject
`repo:infiquetra/infiquetra-aws-infra:environment:staging` or
`repo:infiquetra/infiquetra-aws-infra:environment:production`, respectively.
Grant only `cloudformation:DescribeStacks` and `cloudformation:GetTemplate`
on the matching `stack/<stack-name>/*` resource.

| Environment | Account | Workload stack |
| --- | --- | --- |
| staging | `050922968859` | `CamppsStagingDeployRolesStack` |
| production | `431643435299` | `CamppsProductionDeployRolesStack` |

**Revisit when** workload owners authorize CI to prepare or execute change sets
in either account.

## 2026-11-29 — Scope the CAMPPS developer session to workload inspection

The same developer permission set serves nonproduction and staging. Grant it
the actions needed to inspect stacks, functions and table metadata, read
metrics, and query application logs. Keep deployments in the service release
workflow and privileged Identity Access operations in a separate session.

Local `uv lock` and `uv sync` also require read-only access to the
`infiquetra/campps` CodeArtifact index in nonprod. Scope the authorization
token to its domain, repository reads to that index, and the service bearer
token to CodeArtifact. Package publishing stays with the publishing workflow.
Run live nonprod end-to-end tests through service CI or a profile authorized
for the test. An approved local CDK deployment needs a nonprod administrator.

A project tag alone does not distinguish an operator task from a debugging
task. An explicit action allowlist expresses that distinction. Revisit the
allowlist when a documented developer workflow needs another action on a
specific resource.

## 2026-11-25 — Provision a single `caliber-nonprod` account with a $50/mo budget alarm

**Decision.** Under `Apps`, create `Caliber / NonProd` containing one workload
account (`caliber-nonprod`, `jeff+caliber-nonprod@infiquetra.com`,
`RemovalPolicy.RETAIN`), attach `NonProductionCostControl`, attach a `$50/mo`
`AWS::Budgets::Budget` filtered to `caliber-nonprod`'s `LinkedAccount` (actual
and forecasted alerts at 50%, 80%, and 100% to `jeff@infiquetra.com`), and
assign the operator Identity Center admin user with `AdministratorAccess`.

**Rationale & rejected alternatives.** Combining multiple environments (`dev` +
`staging`) inside one AWS account violates AWS account-isolation guidance and
complicates automation; creating a separate `caliber-staging` account is
unnecessary for Caliber Release 1. Local development runs in Docker, deployed
pre-production runs in `caliber-nonprod`, and `caliber-prod` will be added in a
separate PR when production launch begins.

**Revisit when.** Caliber enters Release 1 production cutover (add
`Apps / Caliber / Production` and `caliber-prod`) or requires a dedicated QA
permission set for automated testing.

## 2026-11-19 — Separate website publishing from foundation deployment

Issue #191 places website publishing roles in a standalone management-account
CDK app. Both roles reuse the account's GitHub OIDC provider and match the
immutable website repository subject for their GitHub environment together with
the exact main ref. A publish job can list its two buckets, write or delete
their objects, and invalidate CloudFront distributions tagged for the website
and the matching environment. The foundation push workflow ignores the
standalone app, stack, and test paths so website-only IAM changes can be
reviewed and deployed independently.

## 2026-10-31 — Revalidate local CDK at every invocation

**Updated.** Offline npm can still use global or cached npx packages; the earlier
locked-install entry's missing-local refusal claim was not established by that
setting. Preserve that held evidence. Invoke a checkout-bound guard instead of
PATH/npx CDK lookup at every workflow and deploy-script call boundary.

The guard compares committed manifest/lock and installed package versions, checks
the declared bin, canonical local package/target, bin resolution and executable
permission, then directly executes that target with the original application
arguments and working directory. It never searches PATH, globals or npm caches.
This is point-in-time local admission, not a tamper-proof executable attestation.
The authentic lock and setup/default versions remain unchanged. New source still
requires both closures, genuine locked setup/invocation and actual CI evidence.

## 2026-10-31 — Install CDK from a committed npm lock

Keep CDK CLI 2.1144.0 in a private root npm manifest and the genuine npm-generated
lock. Shared setup validates the requested exact version against both committed
files, installs with `npm ci --ignore-scripts --no-audit --no-fund --include=dev`,
and verifies the explicit local binary before exporting its path. Another exact
version requires a matching committed lock; there is no unlocked fallback.

The authentic public CLI tarball declares no dependencies or install lifecycle
scripts, so ignoring scripts does not omit a declared installation step. The one
offline metadata-only npm generation used Node 22.23.4/npm 10.9.9 and a private
copy of the qualified public cache, with a cleared child environment. It was not
an application install or CDK execution. Its SRI matches the authentic tarball.

All three former direct Node workflow callers now use the shared locked setup.
Their existing npx arguments remain unchanged. npm 10.9.9's inspected exec source
checks matching local exact packages before registry lookup; subsequent npm/npx
commands are explicitly offline so a missing local package cannot download one.
Ignore node_modules to retain clean-checkout admission. Python/cache behavior,
permissions, triggers and deployment guards remain unchanged. New source needs
both critical reviews and genuine setup/caller/CI qualification before integration;
older local results and the retained Root134 overall REFUSE are not repaired by
this lock. A later merge can trigger foundation deployment and needs its owning
decision. Roll back the manifest, lock, setup and callers together if incompatible.

## 2026-10-31 — Preserve cache-directory discovery failures

Capture `uv cache dir` in a standalone assignment before writing its value to
`GITHUB_OUTPUT`. A command substitution inside `echo` reports the status of
`echo`, which can hide discovery failure. Require one nonempty absolute path;
keep failure, empty, relative and multiline results out of cache setup.

## 2026-10-30

### Preserve deployment dependencies and prove scanner scope independently

**Decision.** Remove the three permanent exclusions for the reusable foundation
deployer and AWS credential/CDK tool actions. Standalone changes to those files
again select the baseline foundation push workflow. Retain only additions owned
by source validation, synthesis validation and tests. No commit/SHA bypass or
workflow disable replaces the trigger. Integration may run the existing pipeline;
the coordinating operator owns its timing after qualification.

**Scanner boundary.** Report totals cannot establish completeness. Run exact
supported scanner versions in their installed environments and record discovery
before execution: Bandit's real file discovery and Semgrep's rule-aware engine
plan. Semgrep's normal auto configuration is resolved once within the same CLI
invocation; the adapter records that actual rule identity, not a second lookup.
Normalized report targets must equal the plan, including ignored/non-applicable
semantics. Bind planned source hashes, command, version and scope digest to the
execution receipt. Missing, duplicated, extra or invalid targets fail closed.

**Checkov.** Independently enumerate parsed CloudFormation resources and their
registered applicable checks. Verify actual registry execution and report check
identities. Observe graph workers at their native boundary, including exceptions
that the pinned SDK's futures otherwise swallow. Require every selected worker
to finish and return its result, including an empty result for inapplicable
checks. Bind native post-filter resource outcomes to exact report identities and
states; missing, extra, duplicate or changed records fail closed. Preserve explicit
UNKNOWN results that Checkov's serializer omits, admitting only CKV_AWS_62/63 on
IAM users, groups or roles whose original source and evaluated configuration both
prove an absent or empty inline-policy list. Malformed policy shapes, other
UNKNOWNs and check exceptions fail closed. Do not invent checks for unsupported
resource types. These pinned SDK observations need renewed qualification if the
scanner version or its native filtering/report projection changes.

**Preservation.** Previous interpolation/Unicode fixes, genuine advisory findings,
reusable contracts and strict required checks remain. The earlier five-path
parser-exclusion decision below is superseded for deployment dependencies.
Focused source/report controls precede the single authorized final fixed-catalogue
scan; exact-head hosted qualification and fresh review remain integration gates.


### Preserve shell values while avoiding pinned nested-parser failures

**Cause.** Semgrep 1.183.0 can reject valid double-quoted non-BMP log labels
while its YAML rules parse a run scalar as Bash. Focused original/quote variants
also expose a distinct failure on GitHub expressions embedded in shell source.
The recorded current-source baseline has 20 internal and eight partial-parsing
errors; not all share the emoji cause. No rule or error is suppressed.

**Decision.** Change only fourteen demonstrated log expressions to adjacent
single-quoted literal/double-quoted expansion forms. Bind expressions as step env
data in nine demonstrated failing blocks, retaining the exact expressions and
intended string/boolean values and quoting their shell use. Version selectors and
tag transport URLs remain single arguments. Inputs, callers, output/status names,
conditions, roles, permissions, actual CDK commands and scanner helpers remain.
No workflow, deployment or cloud command was executed to compare representations.

**Controls.** Inert Bash printf/argument/log controls verify literal argument and
stdout identity, including spaces, quotes and shell-looking variable data. Typed
approval and three-producer quality conditions retain their meaning. Syntax is
checked without execution. Two bounded scans of the exact failing rules establish
the causes and show zero errors for the proposal while still detecting the inert
unsafe eval/pipe controls. This does not by itself establish the full catalogue.
Five exact action/workflow/test paths join deployment exclusions; removal and
mixed foundation/runtime/unknown-path controls retain foundation selection.

**Warning visibility and limits.** Findings remain advisory; genuine tool/report
errors still fail admission. Step-env transport can remediate interpolation
warnings at those converted steps: retain every baseline finding in the comparison
ledger and distinguish source remediation from lost targets or suppressed rules.
Unchanged mutable-action, unsafe pipe and Python findings are not waived. Exactly
one actual-source qualification with the same frozen 1,074-rule catalogue and
Semgrep build is authorized; its full target/finding/residual-error comparison is
the result, not permission to retry or accept errors. Privileged CDK/Checkov and
hosted admission/cache/deployment-boundary qualification remain separate gates.

**Refs.** `tests/unit/test_workflow_parser_compat.py`;
`tests/unit/test_ci_scanners.py`; `tools/ci_scanners.py`.

## 2026-10-29

### Scanner execution errors block admission; valid findings remain advisory

**Author.** Codex
**Decision.** Preserve the current advisory finding policy for Bandit, Semgrep
and Checkov. Require genuine execution, supported report schemas, consistent
counts and nonempty scan targets. Accept a finding exit only when it matches
the fixed CLI invocation and a complete validated report; execution, parsing,
missing-report and integrity failures fail the producer and required summary.
**Rationale.** Semgrep can return zero with scan errors: the reviewed report has
21 findings and 36 internal-matching/partial-parsing errors. These are distinct
from policy findings. Checkov's output-path option creates a directory, even
when its name ends in `.json`; its actual report is `results_json.json` inside.
**Ownership.** Source security runs Bandit and Semgrep. Synthesis owns the sole
CloudFormation Checkov scan, verifies resource coverage, preserves its report
directory, and includes that scan in final synthesis admission. Receipts and
diagnostic logs remain artifacts; summaries report execution and finding policy
without echoing source snippets. Dynamic step results travel as environment data.
**Rejected alternatives.** Blanket soft-fail, treating missing reports as zero,
or accepting arbitrary nonzero exits would preserve false greens. Findings are
not newly suppressed or made blocking. The unused source-job Checkov branch
cannot establish template coverage and is removed.
**Deployment boundary.** Only the four exact scanner helper/test/workflow paths
are added to the existing deployment exclusions. Mixed foundation/runtime edits
still select deployment. GitHub's diff-timeout fallback can still run a workflow;
the owning operator must verify the final diff and observe ordinary pushes.
**Validation.** Actual workflow/helper controls inject CLI and report failures,
retain valid advisory findings, check final producer admission and exercise exact
deployment exclusions with removal and mixed-change controls. Real scanner and
hosted graph qualification remain separate from the CLI transport shims.
**Revisit when.** A scanner/report family changes or a separately approved finding
severity policy replaces the current advisory policy.
**Refs.** `tools/ci_scanners.py`; `tests/unit/test_ci_scanners.py`;
[Semgrep exits](https://docs.semgrep.dev/cli-reference#exit-codes),
[Checkov output paths](https://www.checkov.io/2.Basics/CLI%20Command%20Reference.html).

### Resolve unit imports and pass summary inputs as environment data

**Author.** Codex
**Evidence.** Candidate `898edf3` failed outside collection because pytest's
console entry point did not expose the repository's `tools` namespace. Its
summary also interpolated branch text into Bash before checking unit results;
a valid branch containing shell syntax could exit successfully before admission.
**Decision.** Use `uv run --frozen python -m pytest tests/unit/` so Python starts
with the project root on its import path. Pass all summary metadata, producer
outputs and results through the step environment, with quoted shell expansions
and fixed `printf` formats for displayed data. Retain all six success checks.
**Rejected alternatives.** Excluding guard modules would lose coverage. A broad
`PYTHONPATH` override would obscure the invocation defect. Escaping one branch
payload would leave other shell substitutions and producer outputs exposed.
**Validation.** Both guard imports resolve without `PYTHONPATH`; 89 actual-shell,
command-boundary and index-drift controls pass, including all 43 earlier cases.
Hostile refs are validated with Git; multiline metadata and output payloads
remain literal and cannot bypass a failed result or execute a command. Full
outside CDK execution and hosted graph qualification remain required.
**Revisit when.** Packaging or summary execution changes; preserve the complete
unit target and model environment transport in the regression harness.
**Refs.** `.github/workflows/pull-request-validation.yml`;
`tests/unit/test_pr_validation_ci.py`.

### Require the complete offline unit suite in PR validation

**Author.** Codex
**Decision.** Add an unconditional hosted `tests/unit/` job with read-only
repository access and Python 3.13. Reuse the existing Python setup, reject
manifest or lock rewrites, then run pytest with the frozen dependency lock.
The existing always-running Validation Summary requires explicit success from
this job and all five original producers, including Security Scanning.
**Rationale.** Selected test commands left Organization, SSO and deploy-role
assertions outside PR validation. Running the directory also admits future
offline modules. Advisory scanner findings retain their existing policy.
**Rejected alternatives.** A fixed module list would repeat the coverage gap.
Fixture sharing or removal of overlapping jobs needs separate evidence of
assertion equivalence. Live credential and change-set tests stay in the
explicit nonproduction deployment validation lane.
**Validation.** Behavioral controls execute the workflow's summary shell with
successful, failed, cancelled, skipped and missing producer results. Additional
controls exercise dependency drift and unit-command failure propagation.
Full CDK pytest and hosted graph proof remain required before integration.
**Revisit when.** Measured fixture reuse or job consolidation preserves every
assertion and the existing required check identities.
**Refs.** `.github/workflows/pull-request-validation.yml`;
`tests/unit/test_pr_validation_ci.py`.

## 2026-10-04

### Let tenant-setup's nonprod deploy role read the consolidated e2e store (OD-13)

**Decision.** Add `campps/web-app/e2e/fixture-??????` to the `WorkOsTestUserCredentialRead` statement of `campps-tenant-setup-nonprod-gha-e2e-credentials-policy` (logical id `TenantSetupE2eCredentialsPolicyAC488617`), beside the two grants it already had: the old tenant-setup test-user secret and the identity-access WorkOS API key. This is the one infiquetra-aws-infra permission change the CAMPPS issue 164 operator decision OD-13 allows (child issue infiquetra/campps-tenant-setup#271, plan unit U8). It lets tenant-setup's deploy gate read its test user from the store every CAMPPS consumer now shares, so the old tenant-setup secret can later be deleted. The six question marks match exactly the six random characters Secrets Manager appends (the store's ARN ends `-lorl8b`), so a `campps/web-app/e2e/fixture-previous-*` secret never matches.

**Rejected alternative.** Replace the old tenant-setup secret in the tuple instead of adding beside it. Between this deploy and the tenant-setup change that moves its gate to the store, every tenant-setup push-to-main deploy check would fail. The old resource becomes an inert grant once its secret is deleted; removing it is a QUEUED item, because OD-13 allows one change.

**How it is deployed.** No workflow deploys `CamppsNonProdDeployRolesStack`, and the push-triggered "Deploy Infrastructure" workflow deploys management-account stacks, so the change merges with `[skip ci]` in the squash subject (OD-20) and is deployed from the Mac through `scripts/campps_nonprod_deploy_roles.py deploy`. That script and the live diff test `tests/live/test_deploy_roles_stack_diff_live.py` share one module, so the gate's check and the deploy cannot drift apart. The module loads the SSO credentials in-process and gives children only environment variables, asserts the nonprod account (and again just before deploying), runs only the pinned `npx -y aws-cdk@2.1144.0` against that one stack (Homebrew's 2.1029.1 silently ignores `diff --method` and would create a change set), and refuses any changed resource other than the one policy. These replace the multi-step shell blocks earlier plan drafts used, because a value-asserting live check must be a committed test that fails non-zero. `tests/live/conftest.py` turns any skip into a failure when `CAMPPS_LIVE_IAM_CHECK=1` is set, so missing credentials never pass the gate.

**Revisit when.** The old `campps/tenant-setup/nonprod/workos-test-user` grant is removed (then the script's expected changed resource is the same policy again, and the script should be generalized or retired), or a workflow starts deploying the CAMPPS bootstrap stacks.

## 2026-09-30

### Give the web-app live suites their own nonprod GitHub role

**Decision.** Mint `campps-web-app-nonprod-gha-live-test-role` from `CamppsDeployRolesStack`, only when the registry service is `web-app` and the stack environment is nonprod. Trust is `repo:infiquetra/campps-web-app:environment:nonprod-live-tests` with audience `sts.amazonaws.com`, and the session limit is two hours. The policy is the calls Gate B, `seed_health_lodge.py`, and Gate A make: read the fixture, the seven role secrets, and the WorkOS API key; write the fixture and the activity-leader secret; list, create, tag, and read `founder-<n>` secrets; query `campps-identity-access-nonprod`; decrypt that table's key through DynamoDB with the seam-proof conditions; invoke `campps-registration-nonprod-expiry-sweep`. `sts:GetCallerIdentity` is not listed because IAM does not gate it.

**Rejected alternatives.** A new `ServiceRepository` entry would mint another deploy role. Attaching the same policy to `campps-web-app-nonprod-gha-deploy-role` would not help: that role trusts `environment:nonprod`, and the live workflow uses the `nonprod-live-tests` environment. Copying the deploy role's static-site actions, or its `workos-test-user` secret, grants calls these suites do not make. `secretsmanager:DeleteSecret` belongs to cleanup, which the CI runner does not run. `CreateSecret` on the standing fixture and activity-leader secrets is only the fallback when those secrets are missing; setup creates them and is not part of this run. The looser live-proof `kms:Decrypt` (alias and ViaService only) would also decrypt the registration table. These suites query only the identity table, so the statement uses the seam-proof conditions, including the table-name encryption context.

**Revisit when.** A live spec or seed that this runner executes calls another AWS API, the GitHub environment name changes, or the identity table stops using `alias/campps-platform-nonprod-pii`.

### Keep the founder create suffix, and record what this role leaves to people

**Decision.** Leave `LiveTestFounderSecretCreate` on `campps/web-app/e2e/founder-*-??????`. Leave the session limit at two hours. Do not create the GitHub environment `nonprod-live-tests` from this repository. Leave `secretsmanager:DeleteSecret` off the policy, and treat founder-secret cleanup as an operator job.

**Rationale.** AWS documents the six question marks as the grant for a secret that does not exist yet, and warns that a trailing `*` also matches a longer suffix (Secrets Manager identity-based policies, "Match secret name", <https://docs.aws.amazon.com/secretsmanager/latest/userguide/auth-and-access_iam-policies.html>). The deploy role's `campps/<service>/<environment>/*` covers every secret under a service. It is not evidence that `CreateSecret` drops the six-character suffix. The trust policy already requires `environment:nonprod-live-tests`. The limit to the main branch is a GitHub environment rule, and the original task left creating that environment to the coordinator. The coordinator must create `nonprod-live-tests` with a main-branch-only deployment rule before the role ARN is stored there. Until that rule exists, any branch whose workflow names the environment can assume the role. No wall-clock time is recorded for one full run of Gate B, then `seed_health_lodge.py`, then Gate A. `playwright.live.config.ts` allows 300 seconds per test with one worker, which is not a measurement of the full run. Every scheduled `setup-journey.spec.ts` run creates another `campps/web-app/e2e/founder-<n>` secret and another WorkOS user. Nothing in CI removes them. They accumulate, and each secret is billed. The operator runs that cleanup periodically.

**Rejected alternatives.** Widen `CreateSecret` and `TagResource` to `campps/web-app/e2e/founder-*`. That is the wider form the AWS page warns against, and it was not tried against AWS. Create the GitHub environment in this change. The coordinator owns that environment, and this repository's job was the role. Change `max_session_duration` without a measured run. Grant `DeleteSecret` so CI can delete the founder secrets. Cleanup is not part of the run.

**Revisit when.** The first founder `CreateSecret` returns AccessDenied. A measured local run of Gate B, `seed_health_lodge.py`, and Gate A exceeds two hours. The operator cannot keep up with the founder secrets and WorkOS users the scheduled run creates.

## 2026-09-26

### Permit nonproduction Free Tier reads in the existing Heimdall role

**Decision.** Add only `freetier:GetFreeTierUsage` to the existing nonproduction
monitoring role. This API requires a wildcard resource; the statement is emitted
only for the nonproduction stack. The operator explicitly approved this one
permission and one nonproduction-filtered Cost Explorer validation request
costing $0.01. The existing daily cost request remains one per day, approximately
$0.30–$0.31 per month. No additional recurring query is introduced.

**Scope.** Only `HeimdallMonitoringNonprodStack` is eligible for deployment. No
production, staging, management, Organization or single-sign-on stack change is
part of this work. The home-lab collector narrows cost attribution and alarm reads
to nonproduction and displays unavailable allowance data honestly.

**Rejected alternatives.** Broad billing access, budgets with paid actions,
extra telemetry, and additional Cost Explorer queries are unnecessary for this
read-only display. Necessary existing services remain enabled even when their
spending exceeds the Free Tier.

**Revisit when.** A required allowance cannot be obtained from this API, AWS
changes its pricing, or the operator authorizes a different monitoring scope.

**Verification.** Focused synthesized-template tests constrain the permission to
nonproduction. Deployment and the one paid query require recorded live evidence;
this decision entry alone does not assert either happened.

## 2026-09-25

### Isolate read-only Forge monitoring roles from foundation stacks

**Decision.** A separate CDK app defines one management-account GitHub OIDC role and one alarm-reader role in each distinct CAMPPS workload account. The management role reuses the existing OIDC provider, trusts only `infiquetra/home-lab` on `main`, and may assume only the three named workload roles. Each workload role trusts only that management role. The app uses the repository's current CAMPPS account map and accepts `HEIMDALL_MONITORING_MANAGEMENT_ACCOUNT_ID` for cross-account deploys, falling back to `CDK_DEFAULT_ACCOUNT` for management-account synthesis. Pull request validation tests and synthesizes this app separately. The foundation push workflow ignores only these monitoring files, their journal entries, and the two workflow files changed for this gate, so a monitoring-only merge does not deploy Organization or SSO stacks; manual foundation dispatch remains available.
**Rejected alternatives.** Extending the organization, single sign-on, or existing deployment roles would expand their deployment and permission scope. Creating another OIDC provider or access keys would duplicate identity infrastructure. A changed-file detector job would add workflow complexity for this fixed file set.
**Revisit when.** A workload account changes, alarm monitoring expands to another account, or the monitoring workflow needs an additional AWS action.
**Implementation.** `app_heimdall_monitoring.py` and `infiquetra_aws_infra/heimdall_monitoring_stack.py`.

## 2026-09-09

### Remove the Canary prerequisite-operator bootstrap role

**Decision.** Delete `campps-e2e-canary-nonprod-gha-prerequisite-operator-role` / policy / `CamppsE2eCanaryPrerequisiteOperatorRoleArn`. Tenant Setup fixture-ops and Identity platform-operator-ops roles are removed in their owning stacks; this bootstrap existed only to assume them.
**Rejected alternatives.** Leaving the OIDC role after its only workflow is gone.
**Revisit when.** A later Canary workflow needs a dedicated nonprod operator bootstrap.
**Refs.** infra #162; Jeff cancellation of the reusable testing system.

> **ADR-style records of architectural / pipeline-design / process choices.** When you commit a chosen path over alternatives — pick A over B, flip a flag, change a permission scope, add or remove a workflow stage — capture rationale + tradeoff + revisit-when condition + commit hash.
>
> The point is to make **revisit conditions explicit** so a future Claude (or human) reading "why did we pick X?" gets the answer cold, including when it would be right to reconsider.
>
> **Append new entries to the top.** Format:
>
> ```markdown
> ## YYYY-MM-DD
>
> ### Short title
>
> **Decision.** What we picked + why it wins.
> **Rejected alternatives.**
> - Alternative A: pros/cons
> - Alternative B: pros/cons
> - Why rejected or deferred
> **Implementation.** Commits, phases, code locations (optional).
> **Revisit when.** Specific conditions under which this decision flips.
> **Commit.** PR #N / SHA.
> ```
>
> When new evidence invalidates a decision, **update inline AND move the pre-correction version to `ARCHIVE.md` as SUPERSEDED**.

---

## 2026-09-18

### Coppa-consent CI gets a CodeArtifact-only GHA role, not the deploy role

**Author.** Developer Five (grok-4.6).
**Decision.** Mint `campps-coppa-consent-gha-ci-readonly-role` in the nonprod `CamppsDeployRolesStack` (same stack as the e2e-canary live-proof sibling role — there is no separate CI-roles stack). Trust is GitHub OIDC `aud=sts.amazonaws.com` and `sub` in `{repo:infiquetra/campps-coppa-consent:ref:refs/heads/main, repo:infiquetra/campps-coppa-consent:pull_request}` — no `environment:` binding. Policy is the existing `locked_index` CodeArtifact consume projection: `GetAuthorizationToken` on domain `infiquetra`, `ReadFromRepository` on `infiquetra/campps`, and `sts:GetServiceBearerToken` with `sts:AWSServiceName=codeartifact.amazonaws.com`. Staging and production mint nothing. The GitHub repo secret `AWS_CI_READONLY_ROLE_ARN` is set only after this role deploys live.
**Rejected alternatives.**
- Pointing CI at `AWS_DEPLOY_ROLE_ARN` plus `environment: nonprod` — rejected by coppa-consent DECISIONS 2026-09-08 (#124) and `test_ci_never_references_the_deploy_role` / `test_ci_jobs_bind_no_deployment_environment`. The deploy role's trust is `environment:nonprod` only, which CI subjects never match.
- Putting the grant on the coppa-consent deploy role — CI still could not assume it.
- Using the broader `ci_sync` consume projection — extra metadata reads and an unconditioned bearer token.
**Rationale.** Every CI run since 2026-09-08 failed because `secrets.AWS_CI_READONLY_ROLE_ARN` was empty and the role did not exist. Least privilege at the most-exposed workflow (PR-head code).
**Revisit when.** Other CAMPPS services adopt the same CI-readonly role, or CodeArtifact access moves off OIDC.
**Commit.** (this change)

## 2026-09-17

### Dedicated web-app nonprod WorkOS principal for #68, scoped GetSecretValue on the web-app deploy role

**Author.** Developer Five (grok-4.6).
**Decision.** Provision a dedicated synthetic WorkOS user in the nonprod AuthKit application `client_01KRZ8D8FRWBGVTHSJ1CKR2GW1`, store its bundle at `campps/web-app/nonprod/workos-test-user` (same keys as tenant-setup: `client_id`, `api_key_secret_id`, `email`, `password`, `expected_user_id`), and attach `campps-web-app-nonprod-gha-e2e-credentials-policy` to `campps-web-app-nonprod-gha-deploy-role` with `secretsmanager:GetSecretValue` on that bundle (`-??????` suffix) and `campps/identity-access/nonprod/workos/api-key-??????`. Email is `l7-webapp-e2e@synthetic.nonprod.campps.infiquetra.com`, verified via the User Management API `email_verified: true`.
**Rejected alternatives.**
- Reuse tenant-setup's user: competes for founder-creation quota and mixes service identities.
- Reuse the canary bundle `campps/e2e/nonprod/workos-test-user`: forbidden by the canary decision record.
- A new live-proof role: the assignment asked for the web-app nonprod workflow role, mirroring tenant-setup's deploy-role pattern.
- Static long-lived CI token: WorkOS access tokens last ~5 minutes.
**Implementation.** WorkOS `POST /user_management/users` plus password-grant check; Secrets Manager create in account 477152411873; `_create_web_app_e2e_credentials_policy`.
**Revisit when.** The #68 gate moves onto a dedicated live-proof role like the canary, or Identity issues a CAMPPS person id that should be stored as `identity_person_id`.
**Commit.** (this change)

## 2026-09-08

### Restore Identity-table Decrypt on the Tenant Setup nonprod seam-proof policy

**Decision.** Add one `kms:Decrypt` statement,
`ScopeSeamConsumerTableKeyDecrypt`, to the existing
`campps-tenant-setup-nonprod-gha-seam-proof-policy` on
`campps-tenant-setup-nonprod-gha-deploy-role`. Resource is `*` only because KMS
aliases cannot be named there. Conditions are conjunctive:
`kms:ViaService=dynamodb.us-east-1.amazonaws.com`, encryption-context table name
`campps-identity-access-nonprod`, encryption-context subscriber account
`self.account`, and `ForAnyValue:StringEquals` on
`alias/campps-platform-nonprod-pii`. Existing `events:PutEvents` and
`dynamodb:GetItem` statements stay. No Query/Scan/PutItem, no other KMS action,
no staging/production/other-service grant, no change to the Canary live-proof
role or Identity D8 ops role.

Identity #134 switched that table to the platform PII customer-managed key, so
the already-reviewed GetItem became unusable. This restores that read; it does
not add a new table or action scope. Architect
`4205f3a8f3e88ff76469118919f905b5b6d0c2a8` and Planner
`4712d53a3dcef61a834b57d83514d75be24d4317` bind the statement. This is not
infra #162 bootstrap work.

**Rejected alternatives.**
- *Widen the live-proof or D8 ops-role Decrypt:* different principals and
  owners; the denied caller is the Tenant Setup GitHub deploy role.
- *Copy RegistrationTableKeyDecrypt unchanged:* that statement lacks the
  Identity table/subscriber encryption context required here.
- *Put the key ARN in Resource without conditions:* broader than the reviewed
  alias-plus-ViaService-plus-context pattern; fallback only if this exact
  statement still denies after deploy.
- *Edit the key policy, SCP, or a new role:* not authorized for this unit.

**Implementation.** `_create_scope_seam_proof_policy` in
`infiquetra_aws_infra/campps_deploy_roles_stack.py`; seam-proof assertions in
`tests/unit/test_campps_deploy_roles_stack.py`.

**Revisit when.** A post-deploy REAL-BUS rerun still denies Decrypt with this
statement live (then Resource may become the exact key ARN from the platform
SSM parameter, never condition removal); or the seam proof is retired.

**Commit.** See PR for SHA. Source-only: this decision does not deploy
`CamppsNonProdDeployRolesStack`.

## 2026-09-07

### Preserve exact bootstrap selectors and recover only owned resources

**Decision.** Standard Repair 3 follows Planner `9c73c522` and Architect
[`6f5b609`](https://github.com/infiquetra/campps-tenant-setup/blob/6f5b6099692bb26b7bdd7053b840f0503d0716b4/docs/runs/164/continuation-review-disposition.md):
retain the accepted IAM implementation and strengthen the existing tests against
rendered secret resources. Both approved logical names keep the generated
six-character suffix selector in the exact account/region. Same-name recreation
remains selectable and requires owning setup/configuration revalidation; selector
tests are not live permission proof.

Canary owns signed workflow-name uniqueness and rename regressions; infra owns
coordinated trust changes. B1 may precede exact child roles, whose deployed
outputs and effective trust remain Release/Tester readback responsibilities.
The named pending nonprod protection/main/OIDC/configuration evidence remains
open. All six claims and the existing final-main-message/exact-SHA validation
protocol below stay binding.

For retirement, stop new runs while preserving authorized cleanup. Inspect
original operations, restore only owned suspension lineage/prior state, finish
or retain truthful event obligations, revoke only the dedicated operator grant,
and record incomplete cleanup honestly. Then disable owned bootstrap delegation
and remove its protected binding through the authorized owner procedure.
Outstanding bootstrap and child sessions must expire or receive existing
targeted authorized revocation; stopping new OIDC sessions does not erase them.
Only afterward review removal of B1's role, managed policy and output as a
reverse delta on **current** shared-stack source. Preserve concurrent changes,
the shared OIDC provider, proof/deploy/service roles, accounts, secrets and
durable recovery/audit records. Use only the exact nonprod app/stack and safe
main protocol. Normal cleanup retains reusable roles/account/profile.

**Rejected alternatives.**
- Broad secret wildcards, speculative KMS access, new role-order guards or
  workflow monitors would exceed the demonstrated evidence gaps.
- Shared-stack destruction or a historical template could remove unrelated
  current resources and cannot safely restore owned fixture state.
- Disabling all access before cleanup could strand owned suspension/event
  obligations; stopping OIDC alone would leave child sessions active.

**Implementation.** Existing selector tests and
[`03-login-flows.md`](../ops/03-login-flows.md#owned-cleanup-and-bootstrap-removal).
New selector cases are expected to pass the unchanged reviewed implementation;
there is no fabricated failing-test history. No cloud action is performed.
**Revisit when.** A maintained selector case demonstrates an actual defect, an
approved logical name/role/workflow contract changes, or live readback proves a
binding mismatch; return to the existing owner for a bounded disposition.
**Commit.** PR #163, Standard Repair 3 evidence/docs delta from `31bea23a`.
Completed repair counts remain two standard / zero expert pending whole-batch review.

### Bind this delivery's main merge to a final `[skip actions]` message plus exact-SHA validation

**Decision.** Keep RP-B1's four-file custody and do not edit workflows. For this
bounded delivery only, Delivery Manager / Release must land the reviewed main
commit with literal `[skip actions]` in the **actual resulting main commit
message**, then dispatch existing `pull-request-validation.yml` at a ref fixed
to that final SHA, then deploy only with the local renewed `campps-nonprod`
executor and `python3 app_campps_bootstrap.py` / `CamppsNonProdDeployRolesStack`.
Feature heads and the main-target PR keep ordinary required checks; they must
not carry skip markers. Cancelling a started `Deploy Infrastructure` run is not
prevention. This unit does not merge, dispatch, or deploy.

This does not reopen the 2026-04-25 rejection of casual per-feature `[skip ci]`
markers. That rejection still holds for ordinary commits because squash merges
drop them. Architect coverage `791cf63b1969b9ee09ea357bd1d6281d3903c838` binds
the skip token to the **final merge message** and pairs it with explicit
exact-SHA dispatch, which is the failure the earlier decision named.

**Rejected alternatives.**
- *Normal main merge:* `deploy-infrastructure.yml` at `1435ae1b` triggers on
  every main push with no paths filter and defaults to production/`all` on the
  foundation Organization and SSO stacks. That is an unauthorized deploy.
- *Cancel the foundation run after it starts:* not prevention; the run has
  already launched.
- *Put `[skip actions]` on the feature head or PR body:* GitHub skip tokens
  apply to the triggering commit. A marker on an earlier commit, title, or body
  does not protect the merge commit and would suppress required candidate PR
  checks.
- *Edit `deploy-infrastructure.yml` or add a paths filter:* workflow files are
  outside RP-B1 custody; Architect forbids inferring a workflow change.
- *Treat PR-validation green as bootstrap deploy proof:* that workflow synths
  the default organization app, does not run pytest, and has no AWS deploy
  step.
- *Dispatch `Deploy Infrastructure` for the bootstrap stack:* that workflow
  cannot select `app_campps_bootstrap.py` / `CamppsNonProdDeployRolesStack`.

**Implementation.** Documented in `docs/ops/03-login-flows.md` under the
prerequisite-operator bootstrap. No workflow, pin, or app change.

**Revisit when.** Live merge policy cannot preserve the final `[skip actions]`
message, or branch protection / merge-queue mechanics prevent exact-SHA
dispatch. Then DM returns the concrete constraint to Architect/Planner for an
assigned minimal deployment guard. Do not apply this skip/dispatch protocol to
unrelated repository work.

**Commit.** See PR for SHA. This decision does not merge to main or deploy.

### Add a dedicated nonprod OIDC prerequisite-operator role instead of widening live-proof

**Decision.** Mint one e2e-canary nonprod role,
`campps-e2e-canary-nonprod-gha-prerequisite-operator-role`, in the existing
`CamppsDeployRolesStack`. Reuse the stack OIDC provider. Trust six exact GitHub
claims (audience, subject, repository, environment, `refs/heads/main`, workflow
name `Tenant Setup Prerequisites Nonprod`) with a one-hour session. Permissions
are the locked-index CodeArtifact projection, GetSecretValue on the dedicated
operator bundle and reviewed WorkOS API-key secret, and AssumeRole on the exact
T1 fixture-ops and planned I2 platform-operator names in `self.account`. Publish
only `CamppsE2eCanaryPrerequisiteOperatorRoleArn`. Leave ordinary live-proof and
deploy policies byte-for-byte equivalent.

`_codeartifact_consume_statements` gains an optional `projection="locked_index"`
mode. Default `ci_sync` keeps metadata reads and the unconditioned bearer token
for existing consumers. The bootstrap does not copy `GetRepositoryEndpoint` or
package-metadata actions because the locked-index install does not resolve an
endpoint.

`kms:Decrypt` is omitted. The same WorkOS API-key and operator-bundle secret
reads already in this stack have no Secrets Manager CMK grant, and live secret
inventory was unrun (SSO renewal pending). Adding unused `kms:Decrypt` would
widen authority without evidence.

Infra does not emit `TenantSetupFixtureOpsRoleArn` or
`IdentityPlatformOperatorOpsRoleArn`. Those stay with Tenant Setup RP-T2 and
Identity RP-I2. Runtime configuration must use reviewed deployed outputs, not
synth-predicted ARNs.

**Rejected alternatives.**
- *Widen `campps-e2e-canary-nonprod-gha-live-proof-role`:* that role is the
  retained-read path (aud+sub only, DynamoDB/GetItem, payments PutEvents). Mixing
  bootstrap package/secret/AssumeRole into it would let retained-read inherit
  operator authority.
- *Copy the existing CodeArtifact consume helper unchanged:* it grants
  repository-endpoint and package-metadata reads and an unconditioned bearer
  token. Architect `cc63e089` forbids copying those unless maintained code
  actually uses them.
- *Grant `kms:Decrypt` speculatively with ViaService:* the plan allows KMS only
  if those secret reads use a customer-managed key. No current inventory shows
  that.
- *Emit all three protected-variable outputs from infra:* Architect coverage
  `3f68dc35` binds one infra output; the other two are service-owned.
- *Trust only aud+sub like live-proof:* the bootstrap must fail closed on
  missing repository, environment, ref, or workflow-name claims.

**Implementation.** `infiquetra_aws_infra/campps_deploy_roles_stack.py` —
`_create_e2e_canary_prerequisite_operator_role` and the `locked_index`
projection. Tests in `tests/unit/test_campps_deploy_roles_stack.py`. Operator
flow: `docs/ops/03-login-flows.md`. Synth/diff only
`python3 app_campps_bootstrap.py` / `CamppsNonProdDeployRolesStack`.

**Revisit when.** Live GetSecretValue returns AccessDenied that names a
customer-managed key (then add exact-key Secrets Manager `kms:ViaService` plus
encryption context); the dedicated bundle or WorkOS API-key logical name
changes; or a maintained install path starts resolving
`GetRepositoryEndpoint`.

**Commit.** See PR for SHA. Source-only: this decision does not deploy
`CamppsNonProdDeployRolesStack`.

## 2026-08-20

### Grant campps-platform's nonprod deploy role a dedicated e2e-canary health policy

**Decision.** Attach one optional managed policy,
`campps-platform-nonprod-gha-e2e-canary-health-policy`, to
`campps-platform-nonprod-gha-deploy-role` only. The policy has two statements:
`cloudformation:DescribeStacks` on
`arn:aws:cloudformation:us-east-1:477152411873:stack/campps-e2e-canary-nonprod/*`
and `lambda:InvokeFunctionUrl` on
`arn:aws:lambda:us-east-1:477152411873:function:campps-e2e-canary-nonprod-health`.
The helper `_create_platform_e2e_canary_health_policy` returns `None` unless
`service_repository.name == "platform"` and `target_environment == "nonprod"`.
Resource names are nonprod literals, not interpolated from the environment.

This unblocks campps-platform's enforced e2e canary
(`tests/e2e/test_cookiecutter_deploy.py`), which today skips on
`DescribeStacks` `AccessDenied` and reports green while proving nothing
(infiquetra-aws-infra #156 / campps-platform #43).

**Rejected alternatives.**
- *Widen `_create_platform_foundation_deploy_policies`:* would give every
  future platform-foundation consumer the canary probe grant. The grant is one
  live-proof lane, not a general deploy capability.
- *One statement with both actions:* CloudFormation and Lambda ARNs cannot
  share a resource list without over-granting one of them.
- *Gate on `"campps-platform"`:* the registry name is `platform`; that gate
  would always return `None`.
- *Interpolate `{target_environment}` into the stack/function names:* a
  forgotten environment check would then name staging/production canaries.
- *Add `lambda:InvokeFunction`:* issue #156 names exactly two actions.
  Unconditioned `InvokeFunction` would also allow `aws lambda invoke`. The
  canary function's resource policy already emits both actions for a *different*
  principal. Follow-up only if the live SigV4 GET 403s after this identity
  grant is deployed.
- *Staging or production grants:* the enforced canary runs in nonprod only.

**Implementation.** `infiquetra_aws_infra/campps_deploy_roles_stack.py` —
`_create_platform_e2e_canary_health_policy`. Tests in
`tests/unit/test_campps_deploy_roles_stack.py` call the factory for every
non-matching service/environment pair, assert the exact ARNs, assert attachment
to exactly one role, and hash-freeze the three existing platform nonprod
policies plus staging/production full-registry synth. Plan:
`docs/plans/2026-08-20-platform-e2e-canary-health-iam-plan.md`.

**Revisit when.** The live SigV4 GET returns 403 after this policy is
deployed (then consider `lambda:InvokeFunction` with
`lambda:InvokedViaFunctionUrl=true`); the canary moves to another environment;
or the health function is renamed away from the pinned literal.

**Commit.** See PR for SHA. Source-only: this decision does not deploy
`CamppsNonProdDeployRolesStack`.

## 2026-08-01

### Grant the tenant.read denial gate by literal tenant id, wildcarding only the API id

**Decision.** `campps-tenant-setup-nonprod-gha-tenant-read-deny-gate-policy` grants
`execute-api:Invoke` on
`arn:aws:execute-api:us-east-1:<acct>:*/nonprod/GET/tenants/tenant-out-of-scope-golive`
— exact stage, exact method, and a path terminating in the literal out-of-scope
tenant the gate reads. Only the API id is wildcarded. This stack deliberately
holds no service's API id, and the privilege being wildcarded is "GET one tenant
that does not exist", which is worth nothing on any API in the account.

The gate it enables signs as the deploy role, which is in identity-access's
`SERVICE_PRINCIPAL_ALLOWLIST` with `authorization:evaluate` and no
`subject_actions` — so its denial proves those two lists stay separate rather than
merely proving strangers are refused.

**Rejected alternatives.**
- *Wildcard the path (`GET/tenants/*`)*: an `execute-api` ARN wildcard matches
  across `/`, so this also grants `/tenants/{id}/seed-runs`, `/camps`, `/sessions`
  and every sibling. It reads like a one-route change and is not one. A unit test
  (`test_tenant_read_deny_gate_grant_cannot_reach_sub_resources`) fails if a
  trailing `*` is ever added; verified by mutation.
- *Resolve the API id from SSM*: `/campps/services/tenant-setup/nonprod/api-url`
  exists, but it is a URL and a deferred CFN dynamic reference, so extracting the
  id needs `Fn::Select`/`Fn::Split` gymnastics at synth. Not worth it to remove a
  wildcard that costs nothing.
- *Put the grant in campps-tenant-setup's own stack*: would give exact API ids via
  `arn_for_execute_api` and keep it to one repo, but requires the deploy role to
  attach a policy to itself — a privilege-escalation shape deploy policies should
  refuse, not enable.
- *Use the e2e-canary live-proof role instead*: verified it holds zero
  `execute-api:Invoke` (policy v4: secretsmanager, two dynamodb GetItem, events,
  kms), so it cannot invoke any API, and it is not in the allowlist either. It
  fails both halves of what the gate needs.

**Implementation.** `_create_tenant_read_deny_gate_policy`, gated to
tenant-setup + nonprod (staging and production never hold an invoke grant they do
not exercise). Constant `TENANT_READ_DENY_GATE_TENANT_ID` documents the
cross-repo coupling to `CAMPPS_GOLIVE_OUT_OF_SCOPE_TENANT_ID` in
campps-tenant-setup's deploy-nonprod workflow.

**Revisit when.** The gate moves off a fixed tenant id; the route gains a real
in-scope read the gate should also exercise; or a second service needs the same
shape, at which point the tenant id should become a parameter rather than a
module constant.

**Commit.** See PR for SHA.

## 2026-08-01

### Let Tenant Setup mint its nonprod test-user token without GitHub secrets

**Decision.** Attach one nonprod-only managed policy to the existing Tenant
Setup GitHub deploy role. The policy grants only
`secretsmanager:GetSecretValue` on Tenant Setup's service-owned WorkOS
test-user bundle and
the Identity Access WorkOS API-key secret, each constrained to Secrets
Manager's exact six-character generated suffix. Tenant Setup can then mint a
short-lived user token inside the test process rather than storing an expiring
token in a GitHub Environment secret.

**Rejected alternatives.** Broad access to the Identity Access or E2E secret
namespaces would exceed the proof's needs. Sharing E2E Canary's retained-user
bundle would bind Tenant Setup to a different authorization identity. Reusing
the E2E Canary live-proof role would cross repository trust boundaries.
Keeping static access tokens in GitHub would preserve the expiry failure that
caused this repair.

**Implementation.** `campps_deploy_roles_stack.py` creates and attaches the
guarded policy only for `tenant-setup` in `nonprod`; focused synthesis tests pin
the action, two resource patterns, attachment, environment guard, and
repository isolation.

**Revisit when.** The proof moves to another environment, the bundle contract
changes, or either secret moves to a customer-managed KMS key that requires an
explicit decrypt grant.

## 2026-07-11

### Give the protected nonprod E2E proof its own two-read role

**Decision.** Create a dedicated one-hour GitHub OIDC role for
`campps-e2e-canary`'s protected `nonprod` Environment. Its single managed policy
permits only `secretsmanager:GetSecretValue` on the canonical WorkOS API-key
secret's exact six-character generated-suffix pattern and `dynamodb:GetItem` on
the exact Identity Access nonprod scope table.

**Rejected alternatives.**
- Add the provider secret to the existing deploy role: rejected because the
  live proof needs no CloudFormation, IAM, CDK, or application deployment
  authority.
- Reuse the existing identity-scope readback policy: rejected because it is
  attached to the broad deploy role and cannot establish a two-read runtime
  boundary.
- Add `kms:Decrypt`: rejected because live inventory confirms the secret uses
  the default Secrets Manager key. A customer-managed key would require
  re-planning instead of widening this role.
- Create staging or production equivalents: rejected because no corresponding
  protected live-proof lane exists.

**Implementation.**
`infiquetra_aws_infra/campps_deploy_roles_stack.py` creates the guarded role,
policy, and `CamppsE2eCanaryLiveProofRoleArn` output. Focused assertions in
`tests/unit/test_campps_deploy_roles_stack.py` pin trust, session length,
actions, resources, attachment isolation, environment/repository guards, and
stable synthesis.

**Revisit when.** The live proof moves to another environment, the canonical
secret uses a customer-managed key, the proof requires an additional AWS API,
or GitHub supports an independently reviewed private-repository Environment.

**Commit.** PR #143; source commit `e739fd4`, squash merge `cb9cdcd`.
`CamppsNonProdDeployRolesStack` reached `UPDATE_COMPLETE` in account
`477152411873`. Live readback confirmed the exact role trust and one attached
two-read policy; IAM simulation allowed only the canonical secret read and
scope-table `GetItem` while denying sibling/higher-environment, write, query,
CloudFormation, role-pass, and KMS cases. The existing deploy role did not
receive the live-proof policy.

## 2026-07-05

### Parent-zone ACME access is scoped to one webhook TXT record

**Decision.** Attach a CloudFormation-managed inline policy to the existing
`letsencrypt-route53` IAM user that permits `route53:ChangeResourceRecordSets`
only for the `TXT` record `_acme-challenge.webhooks.infiquetra.com` in the
`infiquetra.com` hosted zone.

**Rejected alternatives.**
- Reuse the Olympus-zone-only policy: rejected because DNS-01 for
  `webhooks.infiquetra.com` must write in the parent hosted zone.
- Grant broad parent-zone certbot access: rejected because certbot needs only
  the ACME challenge name for the webhook ingress certificate.
- Move the certbot user fully into this stack: deferred because the existing
  user and key already back the live webhook TLS role.

**Implementation.** `HomeLabDnsStack` attaches
`home-lab-webhook-certbot-route53` to `letsencrypt-route53`, and
`tests/unit/test_home_lab_dns_stack.py` pins the TXT-record scope.

**Revisit when.** More parent-zone hostnames use the same edge certificate, or
ACME moves to another credential mechanism.

### Home-lab DDNS IAM owns permission, not live A record values

**Decision.** Add a dedicated `HomeLabDnsStack` that creates the
`home-lab-route53-ddns` IAM user and a least-privilege Route 53 policy for the
home-lab webhook records. The stack does not create access keys and does not
own the mutable A record values.

**Rejected alternatives.**
- CloudFormation-owned A records: rejected because a later deploy could revert
  a residential WAN IP back to a stale literal.
- CloudFormation-created access keys: rejected because the secret access key
  would become stack output/state material.
- Broad Route 53 access: rejected because the updater needs only A-record
  UPSERTs for the webhook ingress names plus `GetChange` and record readback.

**Implementation.** `infiquetra_aws_infra/home_lab_dns_stack.py` adds the
policy, `app.py` synthesizes `InfiquetraHomeLabDnsStack`, and
`tests/unit/test_home_lab_dns_stack.py` pins the no-access-key and
record-scope invariants.

**Revisit when.** The webhook edge moves fully to AWS ingress, the home-lab no
longer needs residential DDNS, or the updater can use a short-lived role
instead of a vaulted IAM user key.

## 2026-07-02

### E2E canary identity-scope readback grant (nonprod only)

**Decision.** Plan a single narrowly-scoped managed policy for `campps-e2e-canary-nonprod-gha-deploy-role`, granting only `dynamodb:GetItem` on `campps-identity-access-nonprod`. The grant should be implemented as a standalone optional helper in `CamppsDeployRolesStack`, gated to `e2e-canary` + `nonprod`, mirroring the tenant-setup seam-proof helper instead of broadening the shared `serverless-api` deploy policy.

**Rejected alternatives.**
- Add the grant to the shared serverless deploy profile: would give unrelated services identity-access table readback.
- Add `Query`, `Scan`, batch reads, or table wildcards: unnecessary for the live proof, which requires one `GetItem` against the identity-access nonprod table.
- Add staging or production grants: speculative privilege with no matching e2e-canary lane or live proof requirement.

**Implementation.** `infiquetra_aws_infra/campps_deploy_roles_stack.py` — method `_create_e2e_canary_identity_scope_readback_policy`; `tests/unit/test_campps_deploy_roles_stack.py` — positive role/policy attachment test plus higher-environment, helper-guard, unrelated-service, and tenant-setup regression coverage. Plan: `docs/plans/2026-07-02-e2e-canary-identity-scope-readback-iam-plan.md`.

**Revisit when.** The e2e canary proof runs in staging/production, the readback shape needs a different DynamoDB operation, or a second fixture needs a similar grant and the helper pattern should become a small reusable optional-policy registry.

**Commit.** PR #142, branch `fix/e2e-canary-identity-scope-readback`, implementation commit `ac0b543`; nonprod deploy completed for `CamppsNonProdDeployRolesStack` and IAM simulation returned `allowed`.

---

## 2026-06-23

### Cross-service deploy-role grant for the scope-origination seam proof (tenant-setup nonprod only)

**Decision.** Add a single narrowly-scoped managed policy (`campps-tenant-setup-nonprod-gha-seam-proof-policy`) to the tenant-setup nonprod deploy role, granting `events:PutEvents` on the shared platform bus (`campps-platform-nonprod`) and `dynamodb:GetItem` on identity-access's table (`campps-identity-access-nonprod`). This unblocks the deploy-gated integration test `tests/integration/test_scope_origination_seam_deployed.py` (campps-tenant-setup PR #67), which proves the producer → bus → consumer seam end-to-end against real deployed infrastructure. The grant is implemented as a standalone method `_create_scope_seam_proof_policy` that returns `None` for every service/environment combination except `tenant-setup` + `nonprod`, so the guard is co-located with the grant and easy to audit.

**Superseded in part, 2026-09-08.** The two-action description is incomplete after Identity #134 encrypted that table with the platform PII key. The same policy now also carries one DynamoDB-via-service `kms:Decrypt` for that table; see the 2026-09-08 entry. Staging/production exclusion and tenant-setup-only attachment are unchanged.

**Rejected alternatives.**
- Dedicated seam-proof IAM role: adds OIDC trust configuration, a second role ARN to thread through CI, and operational complexity — disproportionate for a bounded grant that runs in a single lane.
- Broadening the permissions boundary: the boundary governs app-role creation, not the deploy role itself; touching it for a deploy-time test concern mixes two distinct scopes.
- Granting staging/production as well: the proof only runs in the nonprod lane; granting production/staging deploy roles read into identity-access's table would be speculative privilege with no corresponding test gate.

**Implementation.** `infiquetra_aws_infra/campps_deploy_roles_stack.py` — method `_create_scope_seam_proof_policy`; `tests/unit/test_campps_deploy_roles_stack.py` — one positive test + three negative tests.

**Revisit when.** The seam proof is extended to staging or production lanes (at that point, extend the guard condition and add corresponding tests); or the proof is retired (remove the method and its call site).

**Commit.** PR feat/l1-a-seam-proof-deploy-grant / campps-tenant-setup PR #67.

---

## 2026-06-20

### C0.3 — register all CAMPPS services + add a `web-app` deploy profile

**Decision.** Register the 6 missing CAMPPS backend services in `CAMPPS_SERVICE_REPOSITORIES`
(`coppa-consent`, `registration`, `payments`, `health-forms`, `activities-achievements`,
`staff-management` — all `serverless-api`, all 3 envs) so the registry-driven deploy-roles stack
auto-mints their per-service OIDC roles (S4 rides on S3 — no new role code for backends). Add a new,
dedicated `web-app` deploy profile (static-site: S3 + CloudFront + invalidation + CDK-bootstrap baseline)
for `campps-web-app` instead of the default serverless-api, and make `_create_deploy_policies()` raise on
any unrecognized profile. Canonical service set sourced from `campps-context-library`
phase-1a-build-program.md, not the conflicting "7 vs 10" card text. Deploy to nonprod (`477152411873`)
only; staging/production deferred to a reviewer-gated `/deploy`.

**Rejected alternatives.**
- Register `campps-web-app` as `serverless-api` — gives a Flutter Web static client Lambda/DynamoDB/API-GW
  grants it never uses (overprivileged). Rejected.
- Fully defer `campps-web-app` — cleaner, but operator chose to include it provisionally now.
- Keep the silent serverless-api fallback for unknown profiles — a latent footgun; replaced with a guard.
- Trust the cards' literal "7 service repos" — contradicted by the build program (10 backends + web-app).

**Implementation.** Plan: `docs/plans/2026-06-20-c0-3-aws-infra-service-registry-oidc-plan.md`. Touches
`infiquetra_aws_infra/campps_service_registry.py`, `infiquetra_aws_infra/campps_deploy_roles_stack.py`,
`tests/unit/test_campps_deploy_roles_stack.py`.

**Revisit when.** `campps-web-app`'s real CDK stack lands — confirm S3+CloudFront vs Amplify and tighten
the `web-app` profile's least-privilege scope (the profile is shipped **provisional** because the web-app
is an empty scaffold today with no settled deploy target).

**Commit.** PR [#137](https://github.com/infiquetra/infiquetra-aws-infra/pull/137) squash-merged as
`0a69c19` (2026-06-20). Deployed to nonprod `477152411873` via `app_campps_bootstrap.py`
(`CamppsNonProdDeployRolesStack`, additive-only: 40 adds / 0 modify-delete); R5 verified live — all 7 new
roles exist with env-scoped trust `repo:infiquetra/campps-<svc>:environment:nonprod`.
infiquetra-aws-infra#134 + #135 (both CLOSED 2026-06-20); parent campps-platform#10.

## 2026-05-16

### Rename the CAMPPS nonprod account nickname from `campps-dev` to `campps-nonprod`

**Decision.** Rename the workload account nickname from `campps-dev` to `campps-nonprod` everywhere it appears as a human-facing name or local identifier: the AWS Organizations account Name, the IAM account alias (`camppsdev` → `camppsnonprod`, sign-in URL follows), the CDK constant `CAMPPS_DEV_ACCOUNT_ID` → `CAMPPS_NONPROD_ACCOUNT_ID`, CLI profile examples, and the ops/onboarding docs and diagrams. Account ID `477152411873` is unchanged. The account already lives in `Apps / CAMPPS / NonProd`, so this aligns the nickname with the environment it actually represents.

**Rationale.** The account was originally nicknamed `campps-dev` but functions as the shared nonprod environment (it is the OIDC target for the `nonprod` GitHub environment and the `Apps/CAMPPS/NonProd` OU). The `dev` nickname created a split between the account's name and its `nonprod` environment label, which was a recurring source of confusion in deploy docs and the GitHub-environment-to-account mapping. Renaming removes that split.

**Rejected alternatives.**
- Leave the nickname as `campps-dev`: zero churn, but perpetuates the name/environment mismatch and keeps every doc and diagram having to explain that `campps-dev` is really nonprod.
- Rename the CDK construct/logical ID `CamppsDevelopersDevAssignment` and the `CamppsDevelopers` SSO group too: superficially consistent, but renaming the logical ID would force a replacement of the live SSO assignment, and `CamppsDevelopers` names the human group (developers, the people), not the environment. Both were deliberately left as-is.

**Impact.** Naming only, zero functional impact. No change to the account ID, any ARN, OIDC trust policy, deploy-role name, permission set, SSO assignment, or CloudFormation logical ID. `cdk synth CamppsNonProdDeployRolesStack` produces no template change. The CDK constant rename is a pure source-symbol rename (same string value `"477152411873"`).

**Revisit when.** Reconsider the nickname if a dedicated developer-iteration account is ever split out from shared nonprod, at which point `campps-dev` could be reintroduced for that distinct account.

**Commit.** This PR (`chore/rename-campps-dev-to-campps-nonprod`).

## 2026-05-15

### Create CAMPPS staging as a separate CDK-managed AWS account

**Decision.** Create `campps-staging` as its own AWS account under `Apps / CAMPPS / Staging`, managed by CDK from creation forward. This keeps staging blast radius, billing, SCP inheritance, and GitHub environment trust separate from both `campps-dev` and `campps-prod`.

**Rejected alternatives.**
- Reuse `campps-dev` for staging: fastest path, but it blends developer iteration with release rehearsals and makes promotion failures harder to isolate.
- Create a staging OU now but delay account creation: preserves the tree shape, but leaves service workflows and SSO assignments with another placeholder to revisit.
- Put staging inside `NonProd`: simpler SCP attachment, but it hides staging's promotion role and makes GitHub environment mapping less explicit.

**Implementation.** `OrganizationStack` creates the staging OU and `campps-staging` account target. `SSOStack` grants CAMPPS developers access to the staging account. Deploy-role generation adds staging as a first-class environment after the account ID is available.

**Revisit when.** Reconsider a separate staging account if CAMPPS stays single-service and low-risk long enough that account overhead materially exceeds the isolation value, or if AWS Organizations account quota/cost governance makes another account operationally expensive.

**Commit.** Implementation commits `cde7a7f`, `d8ce8c7`, `bda2f8d`, `2787a8b`, and `97cb51a`.

## 2026-05-06

### Use SSO for human CAMPPS access and per-repository OIDC roles for service deployments

**Decision.** Use AWS Identity Center group assignments for human access and registry-generated GitHub OIDC deploy roles for CAMPPS service repositories. Local development can deploy to `campps-dev` through the `CAMPPSDeveloper` permission set, while normal CI/CD deployments use per-service roles in `campps-dev` and `campps-prod` with trust scoped to the exact GitHub repository and environment.

**Rejected alternatives.** 
- Reuse `infiquetra-aws-infra-gha-role` for service repositories: fastest path, but it gives application repos a management-account role that can affect Organizations, SSO, IAM, and foundation stacks.
- Use one org-wide CAMPPS write deploy role: avoids IAM changes when adding repos, but creates lateral movement risk because any trusted repo could deploy with the same write permissions.
- Keep production deployments local-only until the app matures: simple for one developer, but delays auditability, environment protection, and release-flow testing until the riskiest stage.

**Implementation.** `infiquetra_aws_infra/sso_stack.py` defines optional Identity Center group assignments. `github-oidc-bootstrap/github_oidc_bootstrap/github_oidc_stack.py` tightens the management OIDC role to this repo's `main` branch. `infiquetra_aws_infra/campps_service_registry.py`, `infiquetra_aws_infra/campps_deploy_roles_stack.py`, and `app_campps_bootstrap.py` define the workload-account deploy-role target.

**Revisit when.** Reconsider the per-repo registry if CAMPPS has enough repositories that adding a service to this foundation repo becomes a material delivery bottleneck. At that point, prefer automating registry updates or moving the registry to a dedicated CAMPPS bootstrap repo before broadening write-role trust.

**Commit.** Pending — foundation target implemented locally, not yet deployed.

## 2026-04-25

### Create new `Apps>CAMPPS>{Production,NonProd}` OUs alongside existing top-level CAMPPS — additive, not migrative

**Decision:** Let CDK create the new nested CAMPPS scaffolding under `Apps OU` while leaving the pre-existing top-level CAMPPS OU (`ou-f3un-s13dqexp`, with its `workloads/PRODUCTION`, `workloads/SDLC`, and empty `CICD` sub-OUs) untouched. Two CAMPPS OUs coexist temporarily.

**Rejected alternatives:**
- *Import the existing CAMPPS OU into CDK*: would have required a CDK custom resource or CFN import workflow; existing OU has hand-built sub-tree that doesn't match the CDK-target shape; high risk of CFN trying to delete/recreate the live structure containing real accounts.
- *Pre-migrate accounts before deploying CDK*: would have required moving `campps-prod` and `campps-dev` to root, deleting the old CAMPPS, then deploying. Deploy failure would have left accounts orphaned at root.
- *Picked: deploy new structure alongside, migrate accounts as a separate deliberate step*: CDK deploy is reversible (just `cdk destroy` the new OUs if they're empty); account migration is an explicit `move-account` API call per account when ready; least risky.

**Implementation:** No code change required — `infiquetra_aws_infra/organization_stack.py` already creates the new OUs at distinct CDK addresses. The decision is procedural, not in code.

**Revisit when:** SSO permission-set rollout is ready to attach to the new OUs and we want one source of truth in CDK. At that point, run the account-migration step (queued in QUEUED.md as P1) and `delete-organizational-unit` the old top-level CAMPPS once empty.

**Executed 2026-05-02:** Trigger fired — both workload accounts migrated into the CDK-managed tree, all 6 legacy OUs deleted. The dual-CAMPPS situation is over. See [`ARCHIVE.md`](ARCHIVE.md) 2026-05-02 entry.

**Commit:** Procedural — see workflow_dispatch run [24933555533](https://github.com/infiquetra/infiquetra-aws-infra/actions/runs/24933555533) for the deploy that established this state.

### Disable `push: branches: [main]` trigger temporarily during multi-step deploy debug (re-enabled after stabilization)

**Decision:** When a deploy is broken at the AWS layer in a way that requires multiple iterative fixes, defensively cut the auto-trigger so each commit-to-fix doesn't queue another doomed run. Restore once the pipeline is proven end-to-end.

**Rejected alternatives:**
- *Leave auto-deploy on*: every fix-commit triggers a real deploy attempt. Noisy, generates failed-run alerts, leaves CFN stacks repeatedly stuck in `ROLLBACK_COMPLETE` requiring manual cleanup.
- *Use `[skip ci]` in commit messages*: per-commit discipline; easy to forget; doesn't apply to merge commits from squash-merge.
- *Add a `paths-ignore: ['**']` guard*: hacky, hides the disable in non-obvious config.
- *Picked: comment out the `push:` trigger with an inline note explaining why and how to restore*: explicit, version-controlled, easy to revert in a single PR.

**Implementation:** PR #6 commented out `push:` and added a comment block with the exact YAML to restore. PR #8 reverted by uncommenting.

**Revisit when:** A future multi-step debug session lasts long enough that the disable-then-restore overhead exceeds the noise cost. At that point, consider a more permanent guard like a manual gate on production deploys.

**Commit:** PR [#6](https://github.com/infiquetra/infiquetra-aws-infra/pull/6) (disable), PR [#8](https://github.com/infiquetra/infiquetra-aws-infra/pull/8) (re-enable).

### Wrap `cdk deploy` with `uv run` at workflow call sites rather than editing `cdk.json`

**Decision:** Change the workflow scripts in `reusable-aws-deployment.yml` to invoke `uv run cdk deploy ...` instead of bare `cdk deploy ...`. Leave `cdk.json:app = "python3 app.py"` alone.

**Rejected alternatives:**
- *Edit `cdk.json` to `app: "uv run python3 app.py"`*: one-line root-cause fix; applies to all CDK invocations everywhere; helps local devs who forget to `source .venv/bin/activate`. Downside: forces uv as a runtime dependency for any CDK invocation against this repo, including for potential future contributors using plain `pip`/`venv`. Also creates a recursive `uv run` if the caller already wrapped (idempotent in practice, but odd).
- *Activate the venv in the workflow before calling cdk*: extra step, more imperative, deviates from the existing `uv run cdk synth` pattern.
- *Picked: workflow-boundary `uv run` wrapping*: matches `reusable-cdk-synthesis.yml`'s existing pattern, keeps `cdk.json` simple and tool-agnostic, makes the venv contract explicit at the CI boundary where the runner is set up.

**Implementation:** PR #5 changed two call sites in `reusable-aws-deployment.yml` (Organization Stack deploy + SSO Stack deploy). No `cdk.json` change.

**Revisit when:** A third call site is added without remembering the wrapping, or local devs hit the same bug enough to justify the cdk.json change.

**Commit:** PR [#5](https://github.com/infiquetra/infiquetra-aws-infra/pull/5).

### Per-job permissions over top-level (Option B) for `deploy-infrastructure.yml`

**Decision:** Set top-level `permissions: contents: read` (least-privilege baseline) and elevate only the `deploy:` job to `{ id-token: write, contents: write }` for OIDC + git tag push. Leave `post-deployment:` at the top-level baseline.

**Rejected alternatives:**
- *Option A — top-level only with broad perms*: 2 lines instead of 6, all jobs get the elevated token. Simpler. Downside: `post-deployment` doesn't need write access; broader blast radius if any step is compromised.
- *Option B — per-job least-privilege*: 6 lines, defense-in-depth. Matches the precedent set by `pull-request-validation.yml` (which already uses per-job permissions for `code-quality`, `security-scan`, `cdk-synthesis`, `validation-summary`).
- *Picked: Option B*: consistency with existing pattern outweighs the small verbosity cost.

**Implementation:** PR #4 added the two `permissions:` blocks to `deploy-infrastructure.yml`.

**Revisit when:** A new job is added to `deploy-infrastructure.yml` and the per-job pattern becomes painful, OR `pull-request-validation.yml` flips to top-level-only (in which case match for consistency).

**Commit:** PR [#4](https://github.com/infiquetra/infiquetra-aws-infra/pull/4).

---

### 2026-10-31 — I06 pinned setup candidate

Propose Python 3.13.16, uv 0.13.6, Node 22.23.4 and CDK CLI 2.1144.0 as one toolchain change. Freeze root dependency installation and cache the actual uv download directory using exact manifest/lock and installed tool identities. Retain caller overrides, outputs and all validation and deployment controls. Dependency cache hits grant no release authority.

The [source proposal and qualification plan](narratives/2026-10-31-i06-toolchain-source-proposal.md) inventories all nine Python and three Node composite calls. This candidate has no new native qualification. Roll back versions, composites and caller updates together on incompatibility. A future merge triggers foundation deployment and requires a new concrete owner decision after review and validation.
