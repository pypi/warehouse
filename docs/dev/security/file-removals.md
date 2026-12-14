# File removal requests

Deleting an index entry can leave a distribution retrievable by its original
URL. This optional workflow gives project administrators a way to ask staff to
retire the distribution and its separate metadata file from public hosting.
Both the web application and worker leave the workflow disabled by default.

## Try it locally

Use disposable development volumes and synthetic distributions. The development
adapter deletes the selected objects from the two local package volumes.

1. Apply the database migrations. In a local Compose override, set
   `FILE_REMOVAL_BACKEND=warehouse.packaging.local_removal.LocalFileRemoval`
   on both `web` and `worker`. Recreate those services so the scheduler and
   the web application use the same setting.
2. As a project owner, open **Releases**, choose a version and select
   **Options → Delete** for a test file. Check the optional box under
   **Direct downloads**. Confirming deletes the index entry immediately.
3. As a different administrator with project deletion permission, open
   **File removals**. Verify the original identities, retention requirements
   and impact on pinned installs. Enter the filename and approve or decline.
   Declining leaves the index entry deleted.
4. Check the request on **Releases**. The project keeps its name and the file
   registry keeps its filename reservation. Publish any correction as a new
   release with its own URL and checksum.

The development server reads directly from disk. Its adapter removes the
selected objects, metadata and local storage sidecars and probes both mounts.
It refuses production settings. The local server has no CDN.

## Previously deleted files

The normal request stores a server-side snapshot in the same transaction as
file deletion. For older files, the filename registry cannot establish who
controlled the original upload. To enable the historical form, an operator
must additionally configure `FILE_REMOVAL_HISTORY` as a dotted callable.
It receives the request database session, project UUID, requester UUID and
original file UUID. Return
a `warehouse.utils.file_removal.DistributionFile` only if independent records
establish the exact upload and the requester's authority over it. Return
`None` if the association is uncertain. No historical provider is enabled
by default.

An owner can then enter the verified file UUID on **Releases**. The view
checks project identity, file identity, filename reservation and absence
from the live index. Duplicate requests cannot create a second review.
A reused project name grants no access to the former project's requests.
Cases without reliable evidence stay with staff for manual investigation.

### Verify one historical upload from an isolated snapshot

The optional provider is
`FILE_REMOVAL_HISTORY=warehouse.packaging.removal_history.staged_history`.
It requires the removal backend and migrations through `909e286bc451`. The service
reads only case-specific evidence in the application database. Keep credentials
for historical data out of web and worker processes.

1. Establish the exact requester and project UUIDs through a private support
   case. Confirm that the requester currently administers that project.
   Restore a trusted Warehouse PostgreSQL snapshot from after upload and
   before deletion in an isolated environment. Never accept a database,
   digest, download URL or snapshot location from the requester.
2. Provide the operator CLI alone with `FILE_REMOVAL_SNAPSHOT_DSN` using
   the `postgresql+psycopg` driver. Use a read-only role with access to
   the required columns of `release_files`, `releases`, `projects`,
   `file_events`, `journals`, `roles` and `users` in the restored public schema.
   The command uses a read-only transaction and a ten-second statement
   timeout. Its regular Warehouse configuration points to the current
   application database. Protect terminal output and process arguments.
3. Run `warehouse file-history verify --project-id PROJECT_UUID --requester-id USER_UUID --filename FILENAME`.
   A dry run prints the verified file UUID without writing evidence.
   Add `--commit` to stage the identity for 24 hours. Override with
   `--hours` from 1 to 168. A conflict never overwrites an earlier record.
4. Provide only that UUID to the authenticated requester privately.
   The owner form rechecks project permissions, the reservation and the
   live index. Submission creates a pending review. Staging and submission
   cannot approve a request or access file hosting.
5. Restrict writes to the evidence table to the operator role. Run
   `warehouse file-history expire` regularly under that role to delete
   expired rows. Expiration prevents new submissions even before cleanup.
   Clean up the isolated restore under the applicable retention policy.

The query requires a unique upload event and journal action for the same
file, transaction time, project and version. Personal uploads must also
match the requester's individual uploader account. The provider checks
the canonical path against the BLAKE2 digest. The release uploader alone
cannot identify who uploaded each file. Missing
or ambiguous evidence, incompatible older schemas and unavailable snapshots
require manual review. A new project with the same name cannot match the
original project UUID.

The [public metadata table](https://docs.pypi.org/api/bigquery/#project-metadata-table)
retains rows after deletion. Its export lacks the original file UUID and
authenticated uploader UUID. A match there cannot authorize a request.
The workflow makes no change to the metadata table.

### Verify an attested Trusted Publisher upload

Add `--trusted-publisher` to the verification command for a signed upload.
The option is explicit and never falls back to personal
verification. Grant the isolated snapshot reader access to the necessary
columns of `provenance`, `oidc_publisher_project_association`,
`oidc_publishers`, `github_oidc_publishers`, `gitlab_oidc_publishers`,
`google_oidc_publishers`, `activestate_oidc_publishers`, `organization_projects`
and `organization_oidc_issuers`.
Provision current, independently trusted Sigstore verification material
before the offline check. The CLI uses a repeatable, read-only snapshot.

1. Require the exact file event to carry the Trusted Publisher flag and
   OpenID marker, and the matching journal entry to have no named submitter.
   A project token issuance event or a release uploader is insufficient.
2. Locate one PEP 740 provenance row and one bundle for the file UUID.
   For GitHub and GitLab, match its repository, workflow and environment
   to one publisher linked
   to this project in the snapshot. The environment check relies on the
   stored configuration and provenance. The signature does not establish it.
3. Use the existing PyPI attestation library offline to verify every
   signature, issuer, publisher identity, artifact name and SHA-256 digest.
   Require a PyPI publish predicate. For CI, compare the signed commit with the
   file event URL and the certificate owner identifier with the stored
   GitHub owner or GitLab namespace ID. A SLSA statement alone cannot pass.
4. Require the requester's direct Owner role in the restore and check it
   again at staging, submission, approval and worker claim. The snapshot
   shows ownership at the snapshot time. Neither that role nor the signature
   identifies who started the workflow. Independent staff review remains
   mandatory. The verified publisher UUID travels with the approval scope.
   No tokens, claims, certificates or repository URLs are copied into the
   case records.

Google Cloud verification uses the library's Google issuer and certificate
identity policy. The event must have a null publisher URL. A unique matching
account email is sufficient for a registration without a subject restriction.
If the registration pins a subject, require the matching upload record
described below. The signature alone establishes the email identity.

For self-managed GitLab, use only a restored HTTPS issuer registered for the
project's organization by upload time. Match the precise issuer, repository,
namespace ID, workflow, ref or commit and event URL. The ordinary GitLab.com
verification policy stays in place for GitLab.com. A self-managed installation
must have an attestation verifiable under the configured offline trust roots.
The verifier never fetches trust material from the recorded issuer. This
change does not extend the upstream upload service's accepted issuers for
attestations. Confirm real evidence and trust-root availability before use.

### Verify an authenticated upload without an attestation

The proposed optional setting `FILE_REMOVAL_RECORD_PUBLISHER=1` adds a
fingerprint to the existing file-add event for future Google, ActiveState
and self-managed GitLab uploads. It is off by default. Warehouse computes
it using the authenticated publisher configuration, publisher and project
UUIDs, filename, both file hashes, event URL and whether the upload included
verified attestations. The event keeps the same
deletion lifecycle. No raw subject, actor ID, email or token is added.
The digest is a consistency check. Its authority comes from the operator's
trusted restore and the original Warehouse authentication process.

Use `--recorded-publisher` in place of `--trusted-publisher` only if staff
policy allows this evidence. It requires the exact event fingerprint, the
original publisher registration and **no provenance row**. A failed
signature or a restore missing the original provenance cannot fall back
to this route. The checks for direct ownership,
the journal, review and worker remain in effect. The admin page identifies
the evidence type, which is bound to the approval and protected on downgrade.

- Google Cloud requires a nonempty configured subject and email.
- ActiveState requires the recorded organization, project, actor ID and
  matching platform URL. ActiveState currently lacks PyPI attestations.
- Self-managed GitLab requires the organization issuer mapping, namespace ID,
  repository, workflow, environment and an exact commit URL.

No retrospective fingerprint can be created from a public URL. Use manual
investigation for missing evidence, incompatible restores, unknown issuers,
changed registrations or organization-only access. Keep the setting off
until operators have approved event retention, role policy and staged tests.
Roll out the migration, web processes and workers together before using
recorded evidence. The downgrade refuses to discard existing proof types.

## Worker and hosting contract

The scheduler selects up to 25 due requests per minute. A worker commits a
short database transaction to claim one leased request before doing remote
work. The claim checks deletion and read-only flags, both user identities and
the live file registry. The worker compares the approval snapshot with the
original file identity before deriving exact keys. Cache sync and reconciliation
lock the live file row so a refill cannot race past a committed deletion.

A hosting factory receives a worker request and returns an implementation of
`warehouse.utils.file_removal.Hosting`. Every operation must be idempotent.
Raise on any uncertain outcome, including an unconfirmed asynchronous purge.
Production deployment requires an operator-provided implementation that can

- enforce a persistent denial across serving paths and prevent late refills,
- retire the exact active objects in fallback and cache storage under the
  agreed retention policy,
- invalidate full, partial and alternate cached representations,
- check origin absence independently of the denial, and
- probe the public path without following redirects.

Completion requires 404 or 410 for HEAD, GET and a single-byte range GET on
both keys. A lost task or failed confirmation leaves the request eligible for
retry after its lease expires. After five attempts, staff must investigate.
Never report an inconclusive probe as success. The private review record
retains requester, reviewer, scope, timestamps and attempt count. Agree on
its retention period before deployment.

No operation can recall copies on independent mirrors or client machines.

### Hosted adapter

The proposed `warehouse.packaging.hosted_removal.HostedFileRemoval` backend
depends on the optional Fastly file hosting snippets and a worker service
named `file_removal.clients`. The deployment must register a `RemovalClients`
instance with the service and dictionary IDs, the public file hostname,
separate dictionary and purge credentials, a B2 bucket, an S3 client,
the archive bucket name and its expected AWS account ID. Keep these
credentials out of the web application. Grant only the operations needed
to inspect active keys, hide them and purge the corresponding public paths.

The adapter writes two dictionary keys and requires a marked 410 response.
It then uses a conditional delete on a versioned S3 bucket and a B2 hide
marker. These operations retire public access and leave older object versions
subject to the operator's retention policy. The adapter issues hard purges
for both paths, including encoded plus signs, and checks active origin state.

The deployment must also supply a `confirm(operation, paths)` callback.
For `deny`, verify the block has propagated to all serving paths before
origin changes. For `purge`, confirm invalidation covers all cached variants.
A single probe or API acknowledgement cannot establish either condition.
Raise or return false on uncertainty. Leave the backend disabled until
operators have tested both confirmations, dictionary capacity and retention
settings on an isolated service. Stop the worker before changing the edge
policy and preserve existing blocks during rollback.
