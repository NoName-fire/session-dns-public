Harness notes (Claude Code)
- Fan out with the Agent tool: several calls in one message run in parallel. Name a model for each subagent, and give a subagent that edits code `isolation: worktree`.
- You run as a one-shot turn: subagents and background commands must finish before you end the turn. Wait for them, then report.
