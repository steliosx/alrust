# Hosted CI and manual checks

Use standard GitHub-hosted Ubuntu 24.04 runners for project execution. The
nine existing manual workflow paths retain their historical filenames.
Run them in Actions using **Run workflow** on a reviewed ref after the change
reaches the default branch. A PR touching one of these definitions or its
listed helpers also exercises that workflow. The credential-persistence
variants run only for dispatches and same-repository PRs. The ordinary
CI suite remains independent. No private queue, local service, VPN or external runner is needed.

| Workflow suffix | Behavior on hosted runners |
| --- | --- |
| cu-db-stage, cu-entry-supervisor, cu-ref-launcher, cu-ref-supervisor, cu-rest-ae, cu-rest-fz | Keep all six Python 3.12 shards, the locked wheel environment and individual timeouts. The full suite and shard coverage check also stay in CI. |
| reference-guard | Check reference policy with full history and retain guard, checkout binding and stage regression cases. Leave reference pins alone. |
| actions-compat | Verify the four pinned checkout variants and Python version. |
| smoke | Verify the checked-out HEAD equals GITHUB_SHA and emit distinct hosted markers. |

Every job has a read-only contents token. The compatibility test deliberately
checks the credential-persistence behavior of the existing checkout variants.
No new secrets are required. The existing bind and stage helpers are repository
scripts. Their names and output do not attest to private infrastructure.

Review the runner image, checkout SHA, run attempt, test counts and job result.
A pull request normally checks out a merge ref. Compare its tree with the
reviewed head before attributing a result. A dispatch, preflight or skipped
step alone proves no test execution. A passing shard is not a full suite.

**NOT_RUN on hosted infrastructure** — the historical queue protocol,
byte-pinned smoke admission, private guest isolation, teardown and signatures
depend on that separate runner environment. Hosted jobs supply no such proof.
Keep those historical results tied to their original commits. Do not send
the new workflows to that queue or enable a local fallback. Revisit any need
for infrastructure qualification separately before relying on it.
