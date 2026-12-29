---
inclusion: always
---
# Use the organisation's knowledge before writing code

This workspace is connected to the `repo-knowledge` MCP server. It searches all of the
organisation's indexed repositories and the approved coding standard, filtered to what you
are allowed to see. Files outside this folder are only reachable through it.

## Before you write or change code, or write tests

1. Call `standards_for` with the language and the constructs involved
   (for example `language: python`, `topics: ["sql", "logging"]`).
2. Call `search_code` to find existing implementations, helpers and patterns. Reuse them
   instead of writing new ones.
3. For tests, call `find_tests` with the function, class or file and copy the structure,
   naming and fixtures it returns.
4. For broad questions ("explain this repo", "how is this organised"), call `repo_overview`.

## In your answer

- Follow every clause the tools return. Name the clause IDs you applied, e.g. "per SCS-5.1".
- Cite existing code as `repo/path:start-end`, using the locations the tools return.
- Never invent files, functions, APIs or clauses. If the tools return nothing relevant,
  say so before you continue.
- Show changes as diffs and wait for approval before editing files.
