# Offline Result Verification (`rill report`)

A run's stop reason describes *how* execution ended, not whether deliverables exist or are valid. `rill report` (stdlib-only, read-only) inspects saved run/campaign records and verifies concrete workspace deliverables separately without launching an agent or contacting any provider.

```bash
rill report runs/example/campaign_summary.json \
  --workspace ./exports \
  --require-file notes.md \
  --require-json summary.json
```

### Guarantees & Semantics

- **Three-State Separation**: Reports `execution_status`, `model_declared_complete`, and `artifact_checks.status` (`passed | failed | not_checked`) independently.
- **Path Containment**: Every `--require-file`, `--require-json`, or `--sha256 PATH HEX` check rejects absolute paths, parent traversal, and symlinks resolving outside `--workspace`.
- **Conversational Tasks**: Omitting artifact requirements returns `artifact_checks.status == "not_checked"` rather than inventing file obligations from prose.
- **Exit Codes**: `0` when all requested checks pass (or none requested), `1` when any check fails, `2` on invalid arguments or unreadable inputs.
- **Optional Evidence**: Pass `--journal <journal.jsonl>` to summarize verifier review counts and `--metrics <metrics.json>` to inspect recorded continuity denominators honestly (`null` when denominator is zero).
