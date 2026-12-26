# Current release and rollback procedure

## Release the application

1. Confirm authorization, the current `main` revision and any competing releases.
   Check schema, queue and checkpoint compatibility with the previous healthy
   image. For incompatible changes, plan a compatible recovery before merging.
2. Keep [the rollback pin](../.github/rollback-revision) on a known healthy,
   compatible image. When updating it, use the full SHA from a previous successful
   `Deployment verified` log, never the untested candidate. Both workflows read
   this file. Registry inspection confirms availability only.
3. Merge after the required PR checks pass. [Deploy to Oracle Cloud](../.github/workflows/deploy-oracle.yml)
   lists the triggering paths. For an authorized release outside those paths,
   dispatch that workflow on `main` once. Avoid duplicate restarts.
4. The workflow verifies the pinned image, builds the ARM image, drains processing
   to a saved boundary, rejects obsolete releases and restarts the container.
   Deployment and rollback share the `production-deployment` lock.
5. Confirm the run belongs to the merged SHA. Require successful health verification,
   the exact `Deployment verified` SHA and drain cleanup. The verifier checks HTTP
   200, `status=ok` and the expected revision. Use Actions evidence when direct
   site access is off limits. Health alone does not establish UI or provider behavior.
6. After verification, sync `main` and remove only this task's clean worktree and
   merged branches. For squash merges compare the released tree with the PR head
   and check for new work before deletion.

## Failure and recovery

A failed **Verify health** step triggers restoration of the inspected image and
verification of its SHA. A build, drain or restart failure may occur before this
step. Check the failed stage, actual revision and drain cleanup. Do not assume
automatic recovery or report the candidate as deployed. Pause further releases
while investigating.

For an authorized manual rollback, run [Roll back website](../.github/workflows/rollback.yml)
on `main`. Leave the revision blank for the shared pin or supply a separately
verified, compatible 40-character image SHA. The workflow validates and inspects
the image, drains, switches the image, restarts, verifies and releases the drain.
A failed manual verification needs investigation. Do not restore a historical
database or drop [processing checkpoints](../PROCESSING_RUNTIME.md) to revert code.
Historical images in [the archive](../ROLLBACK.md) have no guarantee of availability
or schema compatibility.

## Private operations

Deployment does not authorize edits to existing notes. The five `repair-*` workflows
and `complete-saved-coverage` require a manual run on `main` with explicit
confirmation. Verify the target records, cost and authorization for this run.
A saved request or previous approval does not authorize a replay. Never print
content, URLs, identifiers, provider errors, credentials or private backup material.

Publication date repair reports counts for source, write and verification errors,
concurrent changes and unavailable metadata. Only `no_eligible` and `complete`
succeed. `partial`, `unavailable`, `conflict` and `failed` require investigation.
A conflict means the guarded update matched no row. Preserve concurrent edits.
Do not automatically retry a batch.

For monitoring see [repository operations](../.github/workflows/repository-operations.yml).
A scheduling gap measures time between actual test starts, independently of the
test result. A closed incident or successful dispatch alone cannot prove recovery.

## Temporary recovery data

There is no scheduled backup. The [manual maintenance workflow](../.github/workflows/backup-and-recovery.yml)
defaults to no action. Never publish a backup, attach it to a public build, or upload
an archive to Supabase. Keep each user's pending saves, checkpoints and saved versions.
They support live recovery and do not participate in backup rotation.

- Run `temporary_backup` on `main` only with authorization. Image recovery also
  requires its own option and a verified backup. The same single recovery slot
  covers authorized repairs of notes, quotes and coverage. Each new repair bundle
  includes previous steps in that run. Only completion markers stay in Storage.
- Before the first authorized backup, keep the private age identity offline under
  owner control. Configure only its `age1…` public recipient as the repository
  variable `BACKUP_AGE_RECIPIENT`. Missing configuration stops the backup or repair.
  Never put the private identity in a workflow, repository, or log.
- The workflow encrypts the ZIP locally with age and uploads only ciphertext
  to the automation-owned unpublished draft `xyz-private-temporary`. Never publish
  this draft. GitHub users with repository write access can see drafts.
  To verify recovery on an authorized private machine, compare the download's
  SHA-256 with the filename, decrypt with `age -d -i <identity> -o recovered.zip <download>`,
  and check the ZIP before any separately authorized restore.
- Every replacement reads back the encrypted file and checks its SHA-256
  before deleting older managed assets. A [daily check](../.github/workflows/prune-temporary-backups.yml)
  at 20:17 UTC also keeps only the newest verified copy. Zero or one copy needs
  no change. A changed draft, a partial upload or failed verification stops
  cleanup for inspection. Never remove unrelated assets or the last known good copy.
- For existing Supabase archives or pre-repair snapshots, use `remove_archives`
  or `remove_snapshots` only after reviewing that exact inventory and obtaining
  deletion authorization. Supply the SHA-256 of its sorted lines, each UTF-8
  `name|id|size|eTag` followed by LF. A changed inventory requires review.
  This action skips backup creation, recovery and GitHub release operations.
