# Repository workflow

- After completing and verifying a change or fix, make a focused Git commit and push it to this project's GitHub fork. The local remote is named `fork`; `origin` is the upstream project.
- Commit only the files relevant to the task. Keep deployment settings, credentials, logs, message history, and runtime state out of commits.
- For changes to the Selkies bridge, run `python -B -m unittest discover -s tests` and `node verify.mjs` before committing.
