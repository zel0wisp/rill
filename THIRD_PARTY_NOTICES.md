# Third-Party Notices

This repository (`Rill`) builds on and adapts code from open-source projects:

1. **Microsoft FreeHand** (`https://github.com/microsoft/FreeHand`)
   - License: MIT
   - Adapted files: `src/rill/runtime/` (core stdlib ReAct runtime, provider adapters, lossless calltrace, context compaction) and base `prompt.md`, extended with native Windows shell/process-tree support, unified tool metadata, versioned goals, self-organizing teams, and optional security packs.

2. **Pi (`pi-mono` / `@earendil-works/pi-coding-agent`)** (`https://github.com/earendil-works/pi`)
   - License: MIT
   - Upstream origin of the rolling compaction algorithm adapted in FreeHand's `compaction.py`.
