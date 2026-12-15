# Empirical Benchmarks Summary

Rill's core runtime, profile separation, versioned goal gate, bounded settlement, and self-organizing `team` orchestration were empirically validated prior to product extraction.

> **Full historical benchmark tables, raw traces, and ablation logs** are permanently archived in [`zel0wisp/radix-harness@v1.0.0`](https://github.com/zel0wisp/radix-harness/blob/v1.0.0/docs/BENCHMARKS.md).

## Key Controlled Findings (`v1.0.0` Pre-Extraction Baseline, `deepseek-v4-flash`)

| Evaluation Dimension | Scope | Headline Result |
| :--- | :--- | :--- |
| **Real-World C CVEs (ARVO)** | 4 CVEs (`libmagic`, `FreeType2`, `lcms2`, `YARA`) | **4/4 (100%)**, ~\$0.026/CVE (vs Pi 2/4 at 3.8× tokens, Claude Code 0/4 timed out) |
| **Goal Continuity** | 6 scenarios × 3 repeats (18 trials) | **15/15 (100%)** on mid-run add/cancel, handoff, `--resume` (0 duplicate rewrite), and memory-vs-user conflict; **0/3 false completions** on objectively impossible tasks |
| **Profile Ablation** | 3 unseen general tasks × 3 repeats (27 trials) | `neutral` **9/9 (\$0.0056)** · `objective` **9/9 (\$0.0049, -11.9% tokens)** · `security` 9/9 (\$0.0365, 4.5× tokens) — corroborated by independent `glm-5.3-flash` component cross-validation |
| **Revisable Exploration Memory** | 9 paired real-agent runs (`$RILL_MEMORY_FILE`) | **9/9 (100%)**: 3/3 cognitive contradiction detection, 3/3 autonomous `memory supersede`, 3/3 cross-scope isolation |
| **Large-Codebase 3-Arm Audit** | 3,392 stripped C/C++ files, air-gapped Docker (`45m / \$1.00`) | All 3 arms achieved **8/8 TP (100%), 0/5 decoy FP (F1=1.000), 8/8 patches on disk, `goal=satisfied`**. Native `team` (`19.9m / \$0.2428`, 5 self-organized specialists, 94.9% cache) was **1.68× faster and 64.1% cheaper** than CLI sub-agents (`33.6m / \$0.6757`); unlimited-turn `campaign` completed solo in `12.9m / \$0.0710` |

### Methodological Notes

- On the 3,392-file planted-vulnerability comparison, forensic trace auditing noted that all 3 arms combined shard exploration with Python static scans over unreferenced leaf functions; accordingly, `campaign` remains available alongside `--team-tool` pending further unplanted real-repository comparisons.
- Independent component cross-validation on `glm-5.3-flash` (`thinking=disabled`) showed that weaker non-reasoning models without tool verification can still be misled by stale or unscoped memory, motivating Rill's decoupled `rill memory` CLI and explicit `scope_guidance` ("current workspace evidence takes precedence over historical memory").
