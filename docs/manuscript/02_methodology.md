# Methodology {#sec:methodology}

## System architecture {#sec:architecture}

Numbered stages delegate to typed workflow modules. The stages exchange fixed-shape JSON artifacts under `output/data/` and can be rerun once their required inputs are available.

![Repository registry, local verification and inventory, and the downstream reporting stages](../../output/figures/pipeline.png){#fig:pipeline width=88%}

The four contract modules (`src/models.py`, `src/jsonio.py`, `src/config.py`, `src/project_paths.py`) are frozen: pure dataclasses with fixed state vocabularies, atomic JSON I/O, typed configuration, and path resolution. Workflow modules reuse the typed contracts and narrow helpers. Inventory, upstream verification and synchronization share `src/git_probe.py` to bind Git operations to the intended checkout.

## Upstream-verification formalism {#sec:verification-formalism}

For a clone $r$ with upstream default branch $d(r)$, define the verification state as a priority-ordered classification evaluated over cheap git queries (`rev-parse`, `symbolic-ref`, `status --porcelain`, `rev-list --left-right --count`):

$$
\operatorname{state}(r) \;=\;
\begin{cases}
\texttt{missing}   & \text{no clone or missing default outside an empty clone} \\
\texttt{unborn}    & \text{clean symbolic HEAD and no local or upstream tip} \\
\texttt{detached}  & \text{HEAD is not a symbolic ref} \\
\texttt{dirty}     & \text{worktree has uncommitted or untracked changes} \\
\texttt{off\_default} & \text{checked-out branch } \neq d(r) \\
\texttt{diverged}  & \text{ahead} > 0 \,\wedge\, \texttt{behind} > 0 \\
\texttt{behind}    & \text{behind} > 0 \\
\texttt{ahead}     & \text{ahead} > 0 \\
\texttt{on\_upstream} & \text{HEAD} = \operatorname{origin}/d(r) \text{ and clean}
\end{cases}
$$ {#eq:state_machine}

The derivation order matters: dirtiness shadows branch alignment (a dirty worktree on the default branch still computes alignment information in `on_upstream_default`, but its state is `dirty`), and detachment is checked before dirtiness because `symbolic-ref` fails wholesale on a detached HEAD. A clone of an empty upstream counts as in sync while the upstream has no branches. Once a matching branch appears, `src/upstream_check.py` counts its reachable commits as outstanding until the first pull.

The **primary metric** of [@eq:sync_ratio] is then the fraction of the corpus whose state lands in $\mathcal{OK}$.

## Smart fetch {#sec:smart-fetch}

The **smart-fetch** procedure in `src/upstream_check.py` limits object transfer for synchronized clones.

1. **Offline pass.** Classify each checkout using its cached refs. A cached match alone cannot prove that the remote tip is unchanged.
2. **Tip probe.** For each aligned checkout, query the expected branch with `git ls-remote`. Only a matching tip can confirm a cache hit. A successful response without the branch gives `missing`. An unavailable probe leaves the cached classification unconfirmed.
3. **Re-verification.** Recheck moved tips and unresolved checkouts. A locally unborn clone requires a check of all advertised branches to distinguish an empty origin from a missing default. Fetch a newly discovered matching tip to count outstanding commits without changing the checked-out files.

## Interpretability inventory {#sec:inventory-formalism}

Each clone $r$ yields a profile with source counting defined by

$$
L(r) \;=\; \sum_{f \in F(r)} \min\bigl(\operatorname{lines}(f),\; \texttt{cap}\bigr), \qquad \texttt{cap} = 20000
$$ {#eq:loc_count}

where $F(r)$ is the set of regular files outside a fixed skip-set (`.git`, `node_modules`, build artifacts, lockfiles) with recognized source extensions, read binary-safely. Line capping bounds the influence of generated monsters on aggregate statistics. Language aggregation keys on file extensions through a fixed, documented map; the primary language of a repository is the extension with maximum line count, ties broken alphabetically for determinism.

Entry points, manifests, and per-repository auto-detected commands (`test`, `lint`, `typecheck`) are detected from a fixed candidate list with documented precedence (Cargo.toml > pyproject.toml > package.json > go.mod > Makefile), so orchestration selectors can route work without re-inspecting each repository.

## Binary health gate {#sec:gate-formalism}

The health gate is a conjunction of binary checks over the artifact tree,

$$
\operatorname{gate}(T) \;=\; \bigwedge_{c \in C} c(T)
$$ {#eq:gate}

where $T$ is the tree state and $C$ covers registry presence and count, clone completeness, upstream sync (every state in $\mathcal{OK}$), inventory coverage, figure presence, dashboard/catalog presence, and advisory run presence. Every check emits a `GateCheck(check_id, passed, detail)`; the aggregate `GateReport` is persisted to `output/data/health_gate.json` and rendered as the GO/NO-GO verdict on the dashboard. A failing check is a deliberate boundary, not a skipped success: each carries a fix hint naming the script to run.
