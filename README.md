# Chronos-Loop

**English** · [日本語](README.ja.md)

A local execution ledger for recurring agent work. Give it a set of experiment results: it compares the folds, saves a verification receipt, and writes a morning report. Give it the same input again and it skips the comparison.

![An example with three RMSE folds: compare once, verify the artifact, read the morning report, and rerun with zero new comparisons.](docs/media/research-loop.gif)

The sample's mean RMSE improves from **0.550 to 0.540**, but fold **f2 gets worse**. The report flags that exception for a human rather than quietly promoting the candidate. All numbers above come from the bundled fictional fixture, not a model benchmark.

## Try it in three minutes

**Linux, Git and Python 3.10+.** No API key, model download or package install. The demo runs locally after cloning. Start in a parent directory where you want a new checkout:

```sh
git clone https://github.com/hiromu2001/chronos-loop.git
cd chronos-loop
RUN_ROOT="$(mktemp -d)"
python3 -B -m agent_large init --root "$RUN_ROOT" --example research
python3 -B -m agent_large run --root "$RUN_ROOT" --once --dry-run
python3 -B -m agent_large run --root "$RUN_ROOT" --once
cat "$RUN_ROOT/private/reports/digest-morning.md"
python3 -B -m agent_large run --root "$RUN_ROOT" --once
```

The first run prints `executed=1`. The second prints `executed=0` and `already_done`. Both show one pending human question. The digest is in Japanese; its conclusion in English is: *the candidate wins two of three folds, but f2's RMSE rises by 0.010*. An unchanged rerun neither schedules training nor makes a submission.

### Review steps and history

A human-review step must depend on one or more **earlier comparison** steps.
A comparison may wait for an earlier comparison or the answer to a current
review. Changing the question or its parents creates a different review;
answering an old question does not release work waiting on its replacement.
Removed questions and superseded input versions stay in the ledger, not in
the live work queue. Standalone reviews and reviews depending on another
review are rejected before any work starts.

### Follow the evidence

| Look under `$RUN_ROOT/` | What to inspect |
| --- | --- |
| `private/inbox/exp-001.json` | Baseline and candidate scores for each fold: the input, not a training job. |
| `private/artifacts/` | The comparison JSON and a task-specific verification receipt tied to the input version and artifact digest. |
| `private/ledger.sqlite` | Task and execution history retained between CLI processes. |
| `private/reports/` | A local HTML dashboard and the morning/evening Markdown reports. Nothing is sent. |

For integration, add `--json` to `run` or `status`. Exit codes are **0** normal (including routine human review), **1** execution/verification failure, **2** invalid input/configuration and **3** stopped or needs reconciliation. When multiple reasons apply the order is 3, 2, 1, 0; the JSON lists the individual reasons.

## What the public version does and does not do

- **Local first.** The research example compares existing scores. It does not train models, submit to Kaggle, publish results, send notifications or call a paid provider. Nothing becomes a resident service on install; scheduling is opt-in.
- **Execution is separate from model selection.** Profiles can describe different agents for design, implementation and review. Saving a profile does not authorize an external call. External execution and formal shadow measurement remain held in this release; no live external model adapter is verified. Host-assigned stages return `pending_host` for the host to handle.
- **A backup is not an execution permit.** Restored ledgers are for inspection, not resuming side effects. Old completions do not gain proof retroactively. See the [operating notes](agent_large/docs/OPERATIONS.md).
- **Scope.** Start with one local experiment. Validate dependencies and report freshness against your own acceptance tests before relying on unattended workflows with multiple steps or goals. Windows is unsupported and macOS is unverified. See [requirements](agent_large/docs/REQUIREMENTS.md).

## Where to go next

- [Examples](examples/README.md) and [the Japanese guide](README.ja.md): configure domain thresholds, goals and inputs.
- [Architecture](agent_large/docs/ARCHITECTURE.md): execution ownership, verification, memory and the seven-stage loop. The [kernel](agent_large/kernel/) owns the ledger; the [verification layer](agent_large/verify/) checks evidence.
- [Muse installation guide](INSTALL_FOR_MUSE.md): optional host-assisted setup, separate from trying the local demo.
- [MIT license](LICENSE).
