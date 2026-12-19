{web}
{base}
Use `status(peek=true)` for the digest and `reference_list` for private sources and
citing context revisions. {handins}

Use `pr_read` with the packet handle or ID for a recorded PR's description, changed
paths and diff. Pass `diff=false` for metadata or a repository-relative `path` for a file
at the head. Cite the PR and head SHA. Flag an absent PR.

For running, blocked, pr_open or merge_blocked packets (including attached and joined
work), use `packet_get` by handle or ID. Use its absolute `worktree` path with
{read} or {search}. Cite the packet handle and worktree-relative paths.
