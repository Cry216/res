## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

When the user types `/graphify`, invoke the `skill` tool with `skill: "graphify"` before doing anything else.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- Dirty graphify-out/ files are expected after hooks or incremental updates; dirty graph files are not a reason to skip graphify. Only skip graphify if the task is about stale or incorrect graph output, or the user explicitly says not to use it.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).

## Project Rules

This project is a Telegram AI bot for Kaspi / 1688 supplier negotiation.

Before scanning many files, first use Graphify when `graphify-out/graph.json` exists:
- Use `graphify query "<question>"` for codebase questions.
- Use `graphify path "<source>" "<target>"` for relationships between components.
- Use `graphify explain "<node-or-concept>"` for focused local context.
- Do not scan the whole repository unless Graphify is missing, stale for the task, or insufficient after targeted query/path/explain commands.

Work style:
- Do not rewrite the whole project.
- Make narrow, safe, testable changes.
- Do not change business logic unless the task explicitly requires it.
- Keep the existing manual 1688 login and persistent browser profile flow.
- Do not touch 1688 login/session code unless the task explicitly targets that layer.
- Use PowerShell commands on Windows.
- At the end of coding tasks, always provide the exact test, build, and git commands that were run or should be run.
