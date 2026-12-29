---
inclusion: manual
---
# Review against the coding standard

Use with `#standards-review` in chat, or the `review-against-standards` prompt from the
`repo-knowledge` server.

1. Read the file or change under review.
2. List the constructs it uses (SQL, logging, money, input handling, secrets, HTML
   rendering, tests…) and call `standards_for` with them.
3. Report each violation as: clause ID · file:line · what is wrong · minimal fix.
4. If nothing violates a clause, say so explicitly. Propose fixes as diffs; do not apply
   them without approval.
