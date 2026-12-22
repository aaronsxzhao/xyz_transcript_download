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

Private weekly backups continue independently. Restoring missing images needs
the explicit recovery option and a verified backup. Keep private recovery journals
and backups outside public artifacts. For monitoring see [repository operations](../.github/workflows/repository-operations.yml).
A scheduling gap measures time between actual test starts, independently of the
test result. A closed incident or successful dispatch alone cannot prove recovery.
