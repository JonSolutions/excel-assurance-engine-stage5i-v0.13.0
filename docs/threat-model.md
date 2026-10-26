# Threat model (stage 1)

**Asset:** the integrity of the audit verdict, and the machine running the audit.
**Adversary:** whoever supplies the workbook. Every input is treated as hostile.

| Threat | Control in this build | Test |
|---|---|---|
| ZIP bomb (high ratio, lying declared sizes, overlapping entries) | Caps on *actual* inflated bytes per entry (4 GiB) and in total (16 GiB), ratio cap (500:1 above 10 MiB), overlap detection, entry-count cap; parts above 8 MiB are streamed, never held, so the caps bound work and time rather than memory; worker memory capped at 85% of available RAM | `test_lying_declared_size_is_capped_on_actual_output`, `test_cumulative_cap`, fixture `zip_bomb`, `overlap` |
| Zip-slip / symlinks | Nothing is ever extracted to disk; unsafe names and symlink entries are reported | fixtures `zip_slip`, `symlink` |
| Parser differential (duplicate names, local vs central header mismatch, prepended/trailing data) | Own bounds-checked ZIP parser compares both header sets and accounts for every byte | fixtures `duplicate_entry`, `prepended`, A-ZIP-009 positive |
| XXE, billion laughs, deep nesting, XInclude | expat pass rejects DTD/ENTITY before any expansion; depth cap; defusedxml tree build as a second guard; no resolver | fixtures `xxe`, `billion_laughs`, A-XML-003/005 positives |
| Memory / CPU exhaustion | Audit runs in a separate spawned process with `RLIMIT_AS` (POSIX) and a wall-clock timeout; a killed worker yields `ERROR_DURING_TEST`, never PASS | `test_worker_timeout_is_error_not_pass`, `test_worker_memory_exhaustion_is_error_not_pass` |
| Code execution from the workbook | No macro execution, no external refresh, no formula evaluation, no `eval`/`pickle`/`shell=True` anywhere in the engine | `test_no_source_file_uses_eval_or_pickle` |
| Network exfiltration / remote fetch | Socket connect / DNS resolution patched to raise during audits | `test_network_guard_blocks_connections`, `test_audit_runs_under_network_guard` |
| Modifying the evidence | Input opened read-only once; the SHA-256 is computed over exactly the bytes analysed | `test_original_file_is_never_modified` |
| Engine bug turning into a false PASS | Rule crashes become `ERROR_DURING_TEST`; FAIL/WARN/REVIEW without evidence and gaps without reasons are rejected by the model; unimplemented capabilities are always `NOT_TESTED` | `test_models_and_verdicts.py`, property tests over 6,300+ mutated files |

**Residual risks (not mitigated in stage 1):** no antimalware integration; embedded objects are identified but not
recursively inspected; Windows has no memory rlimit (timeout only); the in-process mode (`--no-isolation`) has no
resource isolation; CFB/encryption detection is a stream-name heuristic.
