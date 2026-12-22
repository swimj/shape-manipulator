---
name: hand-to-sm
description: Submit this thread’s findings as a hand-in to a shape-manipulator project when Justin asks to hand work to sm or its chief.
---

In an interactive sm research thread, use the project and exact source from
the opening instructions. Keep the brief and attachments in `$TMPDIR`. Run
`sm handoff` without requesting extra access. If delivery is uncertain, repeat
the same command once with identical input and attachments in this thread.
It returns the original ID if already delivered. Report any remaining error.

Outside research threads, use the project Justin named or the instance clearly
associated with this work. If the target is ambiguous, use `sm instances` and ask
him which project he means. An exported `SM_HOME` overrides `-i`. Check the target
before submitting.

Write a self-contained UTF-8 brief of up to 32 KiB in a temporary file. Explain the
problem, findings, supporting evidence, proposed scope and any unresolved questions.
Name concrete files, commits or links where relevant. A reader should be able to
assess the brief without access to the chat. Omit credentials and incidental chat history.

Run the following with the actual project, a one-line summary, the brief's path and
a source identifying this Claude Code or Codex thread. Pass arguments as literal
values. Repeat `--ref` for supporting references and `--label` for relevant labels.

```sh
sm -i "$project" handoff --summary "$summary" --body-file "$brief" --source "$source"
```

Report the project and the printed hand-in ID, then remove the temporary file.
For a local hand-in outside research, report a denied instance write and tell
Justin the command needs write access to the selected instance. The chief reviews
the submission with him before creating intake.
