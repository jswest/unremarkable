# Welcome to `unremarkable`.

## General

- **Smallest fix wins**--as long as it actually fixes the issue.
- **No tests**. No official or unofficial test suite. The test is trying it out and seeing if it works.
- **No speculative guards**. I don't want a bunch of edge cases that someone (someagent) imagined taking over the code. If a failure is real, we address it; if not, we don't guard.
- **Self-comment your code**. Comments should be used sparingly, and that should be okay--because your code will use descriptive variable and function names. All things being equal, the more ergonomic--not the more efficient or compact--wins.