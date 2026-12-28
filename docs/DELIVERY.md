# Candidate delivery contract

This describes the development tree. Package version 2.0.0 alone does not identify it.

## Permissions and evidence

* Preview with doctor and run --dry-run. Keep project roles intact. Real OpenCode, Go and Crossproof remain blocked until the corresponding trusted boundaries exist. The offline Go reservation protocol uses one independent database for all client roots and cannot grant production access. It does not measure actual payment.
* Codex and Orca child environments do not inherit the operator's home, token variables or login files. Availability of an executable does not prove authentication, support for model identity, or a working sandbox. Git signing configurations that need an unreviewed program stop delivery. Do not disable repository signing to continue.
* CLI discuss creates a draft. Keep required edits in --must-change, references in --anchor and acceptance constraints in --must and --forbid. Check the draft before promote --approve-draft. Previous unsealed drafts require a new decision. For a bugfix supply a reproducible --repro-command in the supported local sandbox, or an explicitly authorized --waiver-reason. Baseline failure and candidate success need independent review of relevance.
* A required verifier remains required after risk escalation. A successful Crossproof manifest must bind its own run, kind verify, log digest and a gateforge object with run_id, stage VERIFY, candidate_id and input_digest of the complete candidate. A local manifest cannot authorize a live verifier.
* Native reviewers return a single JSON object containing findings, reviewed_files and resolved_ids. Report each previous blocker under its original ID or list it as resolved. Manual observations stay in VERIFY. Injected adapters exercise rehearsal only. Even an UPHELD rehearsal cannot authorize release.

## Rework and recovery

The first-round exit code represents a local observation. It cannot replace remote checks. Submit --ci-evidence for a failed product check or after changing candidates. Supply the matching --ci-exit-code and --ci-log-file. The JSON object must contain repo_id, candidate_id, head_sha, exit_code, log_digest, source, check_run_id (string), attempt (positive integer), cancelled, superseded and baseline_also_failed (booleans). Compute log_digest with gateforge.core.model_invocation.digest on the decoded log string. Reusing a check attempt for a different observation fails. These controller inputs do not establish remote approval.

After CHANGES_REQUESTED, inspect the findings. Only an authorized controller may pass --approve-rework VERDICT_ID to drive. Approval applies to that verdict alone. Stop at --until implement before collecting fresh check evidence. A pending legacy checkpoint with missing input or review evidence reports MANUAL_REQUIRED. Preserve its original state and request ID. Never reissue a request or reconstruct missing receipts from present state.

## External operations

PR callbacks must return the original repository, branch pair, base and head commits, integration tree, candidate ID and a positive unambiguous PR number. The merge provider must support atomic_merge, enforce the validated preconditions, and identify the resulting tree and commit. Reconciliation checks the original operation. Keep mismatches pending. Staging requires the exact merged version before and after smoke checks plus the expected artifact digest. Human confirmation remains separate.
