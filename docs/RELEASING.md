# Releasing Tolokaforge

A tolokaforge release has three independent axes, each cut by its own tag push
and each with its own GitHub Actions workflow:

- **The `tolokaforge` PyPI package** — `vX.Y.Z` tags, cut automatically by the
  "Release (cz bump)" workflow.
- **The `tolokaforge-models` PyPI package** — `models-vX.Y.Z` tags, cut
  automatically by the "Release tolokaforge-models (cz bump)" workflow.
- **The Docker images** — the `image-vX.Y.Z-rc.1` release-candidate tag is cut
  automatically by the "Release (cz bump)" workflow; the stable
  `image-vX.Y.Z` tag is pushed by hand once the rc is verified.

The engine and Docker-image axes share a single version number: the PyPI
release sets it (it owns `[project].version` in the workspace-root
`pyproject.toml`), and the image workflow refuses to publish unless the image
tag agrees with it. The `tolokaforge-models` axis versions independently —
its `[project].version` lives in `tolokaforge_models/pyproject.toml`, and its
tag namespace (`models-v*`) does not overlap the engine's (`v*`) or the
images' (`image-v*`).

## Who can release

The release owners are [`volkov`](https://github.com/volkov),
[`walyoung1`](https://github.com/walyoung1),
[`CiroGamboa`](https://github.com/CiroGamboa) and
[`rsmtnn`](https://github.com/rsmtnn). Ask any of them to cut a release, or for
help when one fails.

Running a release workflow needs write access to this repository, and nobody
else has to approve the run. To get write access, ask `volkov`.

When an owner changes, update this section and remove the previous owner's
access to the repository if they no longer need it. Access is granted per
person, so it does not expire on its own.

## PyPI package — `vX.Y.Z` (automated)

The package release is driven entirely by
[`.github/workflows/release.yml`](../.github/workflows/release.yml) ("Release (cz
bump)"). Run it from the Actions tab as a manual `workflow_dispatch`:

- **`bump`** — `auto` (derive the increment from the Conventional Commits since
  the last tag: `fix` → patch, `feat` → minor, `feat!` / `BREAKING CHANGE` →
  major), or force `patch` / `minor` / `major`.
- **`dry_run`** — compute the bump and changelog and print them without
  committing, tagging, or pushing. A safe preview.

A real run executes `cz bump`, which:

1. Bumps `[project].version` in `pyproject.toml`.
2. Regenerates `CHANGELOG.md` from the Conventional Commit history.
3. Relocks `uv.lock` to the new version (a commitizen pre-bump hook) and folds it
   into the release commit (see [Relocking `uv.lock`](#relocking-uvlock)).
4. Commits `chore(release): bump version to X.Y.Z`.
5. Creates and pushes the annotated `vX.Y.Z` tag.

The version and changelog are owned by commitizen. **Do not hand-edit
`[project].version` or `CHANGELOG.md`** — the bump derives both, and manual edits
desync the two.

Pushing the `vX.Y.Z` tag then triggers two tag-driven workflows automatically:

- [`publish-tolokaforge.yml`](../.github/workflows/publish-tolokaforge.yml) —
  builds the wheel + sdist with the locked build backend (see
  [Relocking `uv.lock`](#relocking-uvlock)) and publishes them to PyPI via
  OIDC trusted publishing (no stored token), then creates a GitHub Release.
- [`release-gate.yml`](../.github/workflows/release-gate.yml) — runs lint, task
  validation, and the unit / canonical / integration test lanes against the
  tagged commit.

If `auto` finds no releasable commits since the last tag, the workflow exits
cleanly without cutting a release.

## PyPI package — tolokaforge-models `models-vX.Y.Z` (automated)

The `tolokaforge-models` wheel — model data files, the 39 `ModelCertificate`
registry, and the per-model policy subclasses — ships on its own release
cadence. The release is driven entirely by
[`.github/workflows/release-models.yml`](../.github/workflows/release-models.yml)
("Release tolokaforge-models (cz bump)").

**Model onboardings release themselves.** When an `integrate:` commit touching
`tolokaforge_models/` lands on `main`,
[`release-models-on-integrate.yml`](../.github/workflows/release-models-on-integrate.yml)
calls the workflow below with `bump: minor`, so a new model reaches PyPI with
nobody in the release path. That is the whole point of ADR-0030's split: a
consumer picks the model up by moving its `tolokaforge-models` pin, and the
engine version does not move. `minor` rather than `auto` because `integrate:`
is not a Conventional Commit type — `auto` would have nothing to derive from —
and it leaves the patch axis free for fixing a model that shipped wrong.

Everything else (a hand-edited price, a docstring, a certificate correction) is
still a manual `workflow_dispatch` from the Actions tab, so routine maintenance
does not consume version numbers:

- **`bump`** — `auto` (derive the increment from the Conventional Commits
  since the last `models-v*` tag: `fix` → patch, `feat` → minor,
  `feat!` / `BREAKING CHANGE` → major), or force `patch` / `minor` / `major`.
- **`dry_run`** — compute the bump and changelog and print them without
  committing, tagging, or pushing.

A real run enters the `tolokaforge_models/` directory and executes
`cz bump` against the per-project commitizen config
(`tolokaforge_models/pyproject.toml` `[tool.commitizen]`). The bump:

1. Rewrites `tolokaforge_models/pyproject.toml` `[project].version` and
   `tolokaforge_models/src/tolokaforge_models/__init__.py` `__version__`.
2. Regenerates `tolokaforge_models/CHANGELOG.md` from the Conventional
   Commit history.
3. Relocks the workspace-root `uv.lock` (a commitizen pre-bump hook) and
   folds it into the release commit.
4. Commits `chore(models-release): bump tolokaforge-models to X.Y.Z`.
5. Creates and pushes the annotated `models-vX.Y.Z` tag.

Pushing the `models-vX.Y.Z` tag triggers
[`publish-tolokaforge-models.yml`](../.github/workflows/publish-tolokaforge-models.yml),
which builds the wheel with `uv build --package tolokaforge-models` and
publishes it to PyPI via OIDC trusted publishing (no stored token), then
creates a GitHub Release. The engine's `Release Gate` workflow does not run
against a `models-v*` tag — engine and models test lanes are separately
sequenced.

### When the models wheel starts needing a newer engine

`minimum_engine_version` in
[`tolokaforge_models/src/tolokaforge_models/__init__.py`](../tolokaforge_models/src/tolokaforge_models/__init__.py)
is the models wheel's declared engine floor, and it is **not** maintained by
`cz bump` — it is a hand-set claim about what the data needs.

Raise it in the engine release PR whenever the bundled data starts using a key
the previous engine cannot construct. The floor can only name a version that
exists, so it cannot be raised in the feature PR that introduces the key: the
engine version has not been cut yet, and setting a future floor would fail the
import gate on every developer tree.

The failure this prevents is quiet. `_check_minimum_engine_version` passes
whenever the declared floor is satisfied, so an engine below the *real*
requirement boots normally and then raises `TypeError` from the policy
constructor at the first capability build — mid-run, not at startup. A
`pip install -U tolokaforge-models` against an engine that predates the key is
enough to trigger it, and only for the models that use it, so it reads as a
provider-specific bug rather than a version mismatch.

Checklist when cutting an engine release that carries a new data-facing key:

1. Cut the engine release first, so the version exists.
2. Raise `minimum_engine_version` to that version.
3. Then cut the models release, with `bump` chosen explicitly (`minor` for new
   data) and checked with `dry_run: true` first. The PR that introduced the
   key is often an engine-side `feat!:`, which `auto` reads as `major` (see
   [commitizen scope limitation](#commitizen-scope-limitation)); the engine
   pins `tolokaforge-models>=1.0.0,<2.0.0`, so a `models-v2.0.0` cut that way
   cannot be installed next to any released engine.

Between steps 1 and 2 the floor still admits the previous engine. The engine
refuses an older *wheel* mechanically (`_merge_out_of_tree_policy_registrations`
checks each registered class against `_SLOT_SURFACES`), but a newer wheel on an
older engine has only the floor. So a policy class that depends on an engine
attribute checks for it where it is imported and raises naming the upgrade:
`tolokaforge_models.policies.gemini._require_engine_wrap_surface` (the `$ref`
wrap, `wraps_part_reference_tool_results`) is the pattern. The check is the
backstop for that window, not a substitute for step 2.

The version and changelog are owned by commitizen. **Do not hand-edit
`tolokaforge_models/pyproject.toml` `[project].version` or
`tolokaforge_models/CHANGELOG.md`** — the bump derives both, and manual edits
desync the two.

### Trusted publisher configuration

The PyPI project `tolokaforge-models` is registered with a Trusted Publisher
configuration bound to this repository:

| Field | Value |
| --- | --- |
| Owner | `Toloka` |
| Repository | `tolokaforge` |
| Workflow filename | `publish-tolokaforge-models.yml` |
| Environment | `release` |

The publish job on `publish-tolokaforge-models.yml` declares
`environment: release` and `permissions: id-token: write`; PyPI's Trusted
Publisher backend resolves the workflow's OIDC token against the entry above
at publish time. No API token is stored in the repository. The TestPyPI
counterpart follows the same shape under the `testpypi` environment.

The `release` environment deploys only from tags matching its allowlist (Settings →
Environments → `release` → Deployment branches and tags): `v*`, `models-v*`, `langfuse-v*`,
`adapter-terminal-bench-v*`, `image-v*` and `image-v*-rc.*`. A publish triggered by a tag
outside the list is rejected before its job starts ("not allowed to deploy to release due to
environment protection rules"), so a new tag axis needs its pattern added before its first tag.

### TestPyPI dry run

To validate the build + publish path without cutting a real release, run
`publish-tolokaforge-models.yml` from the Actions tab as a
`workflow_dispatch` with `target = testpypi`. The workflow builds the wheel,
uploads it as an artifact, and publishes to
[test.pypi.org](https://test.pypi.org/project/tolokaforge-models/) under the
`testpypi` environment via `uv publish ... --publish-url
https://test.pypi.org/legacy/ --trusted-publishing always`. No tag is
required and no PyPI release is cut. Bump `[project].version` locally on a
throwaway commit if the run overlaps an already-published version — TestPyPI
refuses re-uploads of a used version string.

## PyPI package — tolokaforge-langfuse `langfuse-vX.Y.Z` (manual)

The `tolokaforge-langfuse` wheel — the Langfuse trial observer of ADR-0047 (packaging
amendment): the OTLP exporter, the trial-end projection, the attachment step, the deployment
profile — ships on its own cadence so a receiver-side fix reaches a deployment without moving its
engine pin. The release is
[`.github/workflows/release-langfuse.yml`](../.github/workflows/release-langfuse.yml)
("Release tolokaforge-langfuse (cz bump)"), a `workflow_dispatch` with the same `bump` /
`dry_run` inputs as the models release; nothing cuts it automatically. It enters
`tolokaforge_langfuse/` and runs `cz bump` against the per-project commitizen config: the bump
rewrites `tolokaforge_langfuse/pyproject.toml` `[project].version` and
`src/tolokaforge_langfuse/__init__.py` `__version__`, regenerates
`tolokaforge_langfuse/CHANGELOG.md`, relocks `uv.lock`, commits
`chore(langfuse-release): bump tolokaforge-langfuse to X.Y.Z` and pushes the annotated
`langfuse-vX.Y.Z` tag, which triggers
[`publish-tolokaforge-langfuse.yml`](../.github/workflows/publish-tolokaforge-langfuse.yml)
(build with `uv build --package tolokaforge-langfuse`, OIDC trusted publishing, GitHub Release).

The PyPI and TestPyPI projects trust `publish-tolokaforge-langfuse.yml` in this repository
(environments `release` / `testpypi`, as for the models wheel), and the `release` environment
allows `langfuse-v*` tags (see "Trusted publisher configuration" above). The first release was
`langfuse-v0.2.0`.

### The plugin contract version

`tolokaforge.observability.factory.PLUGIN_API_VERSION` (engine) and
`tolokaforge_langfuse.__api_version__` (plugin) name the contract between the two: the `build`
signature of the `tolokaforge.trial_observers` entry point, the `TrialObserver` hooks and the id
contract. They are not maintained by `cz bump`. Bump both, in the same PR, only when that contract
changes; cut the engine release first, then the plugin's, so a deployment that moves one pin at a
time sees a clear run-start error naming both versions rather than a mid-run failure. The engine's
`otel` extra pins `tolokaforge-langfuse>=0.1.0,<1.0.0`: raise the lower bound in the engine
release that changes the contract.

## Docker images — `image-vX.Y.Z-rc.1` (auto) and `image-vX.Y.Z` (manual)

The first-party images —
`tolokasoft1/tolokaforge-{runner,db-service,rag-service,mock-web,grader,standalone}`
— are published by [`publish-images.yml`](../.github/workflows/publish-images.yml),
which fires on any pushed `image-v*` tag. The first five are the per-component
distributed stack; `standalone` is the all-in-one single-container image (see
[ADR-0056](adr/0056-all-in-one-image.md)). The release workflow cuts the
release-candidate tag `image-vX.Y.Z-rc.1` for you; the stable tag `image-vX.Y.Z`
is pushed by hand once the rc is verified.

**Standalone publish cadence.** The five scale-out images publish on **every**
`image-v*` tag. The heavier, multi-arch `standalone` image publishes **only on
MINOR and MAJOR releases** (`image-vX.Y.0`), and is **skipped on patch
releases** (`image-vX.Y.Z` with `Z > 0`) to keep its two-runner cross-arch build
off every patch. A `setup` job in the workflow computes this gate (`patch == 0`) and
emits both the build matrix and the name list every retag/move/digest loop reads,
so the matrix and the loops always agree on whether `standalone` is in. **To
publish `standalone` (and all images) off-cycle at any version** — e.g. for a
patch, or ad-hoc — run the workflow manually from the Actions tab
(`workflow_dispatch`) with the **`publish`** input set to `true`: it logs in and
pushes the immutable `:X.Y.Z` tags for the **current `pyproject` version**,
always including `standalone`. (It pushes immutable tags only — it does not run
the rc-smoke gate or move `:latest`/`:X.Y`.)

The workflow builds the wheel once;
`runner` and `rag-service` are layered from that artifact, `grader` and
`standalone` build their own wheel in-container from the source slice, and
`db-service` and `mock-web` need no wheel.

The five scale-out images are `linux/amd64` only; the standalone compose recipe
pins `platform: ${TOLOKAFORGE_PLATFORM:-linux/amd64}`, so Apple-Silicon hosts run
those under emulation. The all-in-one `standalone` image is the exception — it is
published **multi-arch** (`linux/amd64` + `linux/arm64`) so it runs natively on
Apple Silicon, ARM servers (Graviton), and Intel/Windows alike. Each arch is
built on its **native runner** (`amd64` on `ubuntu-latest`, `arm64` on the free
`ubuntu-24.04-arm` public-repo runner) in the `publish-standalone` job and pushed
by digest; `merge-standalone` then assembles the two digests into one manifest
list with `imagetools create`. Native per-arch builds — not QEMU — are what let
the standalone push reuse the same anonymous-base-pull trick the scale-out images
use (a multi-arch push would 401 re-resolving the `library/python` base index
under the repo-scoped token).

### Version guard

Before building, the workflow asserts that `image-v<base>` equals the
`pyproject` `[project].version`, with any `-rc.N` suffix stripped from the tag
first. The image tag must therefore match the package version cut by the PyPI
release. The two axes share one version number but are separate tag pushes.

### Release-candidate, then stable

Every image release goes through a release candidate first.

1. **The rc tag is cut for you.** When "Release (cz bump)" cuts `vX.Y.Z`, it also
   pushes `image-vX.Y.Z-rc.1`. That routes through the `pre-stable` deployment
   environment, pushes the immutable `:X.Y.Z-rc.1` tags, and runs a keyless
   rc-smoke against the freshly-pushed images. It does **not** move `:latest` or
   `:X.Y`.

2. **Verify the rc** — pull the `:X.Y.Z-rc.1` images and smoke them yourself.

3. **Push the stable tag.**

   ```bash
   git tag image-vX.Y.Z
   git push origin image-vX.Y.Z
   ```

   This routes through the `release` environment and pushes the immutable
   `:X.Y.Z` tags. Only **after** the smoke gate passes does the workflow move the
   `:latest` and `:X.Y` moving tags onto that digest, then publish a GitHub
   Release listing each image's digest.

### Dry run

Running `publish-images.yml` from the Actions tab as a `workflow_dispatch` with
`publish` left `false` (the default) builds every image — including the
multi-arch `standalone` — **without** logging in or pushing: a safe pre-check
that the Dockerfiles and wheel still build. Set `publish: true` on that same
dispatch to turn it into the off-cycle real publish described under *Standalone
publish cadence* above.

## Relocking `uv.lock`

`tolokaforge/docker/image-constraints.txt` is `uv.lock` exported as pip
constraints; image builds and CI installs run under it. Every workflow
`uv build` — the five publish workflows and CI's `wheel-install-gate` — passes
it as `--build-constraint`, so the build backend (`hatchling`, `packaging`) is
the locked version, and the release workflows install commitizen with
`uv sync --locked` under uv 0.9.5, the version CI pins. The `image-constraints`
pre-commit hook regenerates it whenever `uv.lock` changes, and
`tests/canonical/test_image_constraints_match_lock.py` fails when the two
disagree. Commit the regenerated file with the lock:

```bash
uvx uv@0.9.5 lock
uv run pre-commit run image-constraints --files uv.lock
```

Relock with uv 0.9.5, the version CI pins: `[tool.uv] required-version` admits
every 0.9.x, and another uv may write a different lock or export. CI runs the
hook under 0.9.5, so a diff it reports is the 0.9.5 export.

The commitizen pre-bump relocks of the three release workflows move only
workspace members' versions, which the export omits, so release commits leave
the constraints file unchanged.

Every `uv lock`, the release workflows' relocks included, reaches
`https://download.pytorch.org/whl/cpu`: the `image-services` dependency group
resolves `torch` from that index.

## Typical order

The engine + image release and the `tolokaforge-models` release are
independent axes, each with its own tag and workflow. But they are **not
symmetric on first publish** — the engine wheel declares
`tolokaforge-models>=1.0.0,<2.0.0` in `[project].dependencies`, so
`pip install tolokaforge==<version>` fails to resolve until the models
wheel exists on PyPI. **Publish `tolokaforge-models` first, then the
engine.** After both have shipped once, subsequent releases on either
axis are order-independent.

For the first-time cutover (this milestone) — models before engine:

1. Run "Release tolokaforge-models (cz bump)" to cut `models-v1.0.0` and
   publish `tolokaforge-models 1.0.0` to PyPI. Verify the wheel appears
   at https://pypi.org/project/tolokaforge-models/.
2. Then run "Release (cz bump)" to cut `vX.Y.Z` on the engine, publish
   `tolokaforge`, and push `image-vX.Y.Z-rc.1`.
3. Verify the rc images.
4. `git tag image-vX.Y.Z && git push origin image-vX.Y.Z` to publish
   stable images.

For any subsequent release once both wheels have shipped, either axis can
go first:

- **Engine + image axis** — same steps 2-4 above; `pip install tolokaforge`
  resolves `tolokaforge-models` from PyPI (existing 1.x satisfies the pin).
- **`tolokaforge-models` axis** — "Release tolokaforge-models (cz bump)"
  cuts `models-vX.Y.Z`, regenerates `tolokaforge_models/CHANGELOG.md`,
  publishes to PyPI. No image tag; the wheel ships data, not runtime.

### `models-v1.0.0` is hand-tagged

`release-models.yml`'s `cz bump` derives an *increment* from the
Conventional Commits since the last `models-v*` tag. Before the first
publish there is no such tag, so a bump would land the wheel *past* 1.0.0
even with `models_v1.0.0`'s pyproject already at `1.0.0`. **The very
first models release is created by hand**:

```bash
git tag models-v1.0.0
git push origin models-v1.0.0
```

The tag push fires `publish-tolokaforge-models.yml`, which builds the
wheel and uploads via OIDC. All *subsequent* models releases go through
`release-models.yml`.

### commitizen scope limitation

`release-models.yml` runs `cz bump` with `working-directory:
tolokaforge_models`. That controls which config commitizen reads and
where it writes; it does NOT filter the *commits* commitizen scans.
Every conventional commit reachable from `HEAD` since the last
`models-v*` tag participates in the increment derivation. In practice
this rarely matters — Milestone 29's split is why per-tree cadence
exists — but if an engine-only PR lands a `feat!:` between two models
releases, the next `models-v*` bump reads it as `major`, and the engine's
`tolokaforge-models<2.0.0` pin then refuses the wheel. Set the
`workflow_dispatch` `bump` input to `patch` / `minor` explicitly whenever
an engine `feat!:` has landed since the last `models-v*` tag.

## Downstream data-resource consumers

The `tolokaforge-models` wheel ships three bundled data files external
tooling reads at runtime: `pricing.json`, `model_presets.yaml`,
`providers.yaml`. Downstream consumers (leaderboards, cost analysers,
integration scripts) must reach these through the public accessor API
on `tolokaforge.core.model_data` rather than through raw
`importlib.resources` lookups:

```python
from tolokaforge.core.model_data import (
    bundled_pricing_path,
    bundled_presets_path,
    bundled_providers_path,
)

pricing_path = bundled_pricing_path()  # -> pathlib.Path
```

Each accessor returns a `pathlib.Path` when the file exists and raises
`FileNotFoundError` when it does not. Both surfaces are public API, stable
within the `v0.17.x` minor series; signature or semantic changes require a
deprecation announcement in the CHANGELOG.

### Missing vs empty — the fail-loud split

The accessor and the consumer share a two-layer fail-loud contract:

- **Accessor layer** — verifies the resource file exists on disk. Raises
  `FileNotFoundError` if it does not. Does NOT read or validate contents.
- **Consumer layer** — verifies the file's parsed content is well-formed
  and non-empty. Raises `ValueError` on malformed JSON/YAML, on an empty
  document, or on a top-level payload of the wrong shape.

Downstream consumers must NOT skip the empty-content check on their side.
An empty-but-present file is not a supported install shape; treating it as
"pricing is `{}`" produces silent zero-cost leaderboards, which is worse
than a loud startup error.

Never wrap either layer in a try/except that swallows the exception and
returns an empty dict. Silent-swallowing a missing pricing table produces
zero-cost columns in leaderboards — a silent-wrong outcome AGENTS.md Core
Rule 1 rejects. Downstream consumers must let the raise propagate to
startup, not translate it into an empty mapping.

### Resource location

The accessors abstract the resource location. The module-level
`_DATA_ROOT` constant in
[`tolokaforge/core/model_data.py`](../tolokaforge/core/model_data.py)
points at `tolokaforge_models.data`; consumer code depends only on the
`Path` returned and the `FileNotFoundError` semantics.

See [ADR-0030 § "Downstream data-resource consumers"](adr/0030-tolokaforge-models-split.md#downstream-data-resource-consumers-new--widening-revised-2026-08-07)
for the rationale ADR-0030 chose fixing consumers up-front over shipping a
forwarding stub in the engine.

### Bumping `minimum_engine_version` on the models wheel

The `tolokaforge_models.minimum_engine_version` PEP 440 specifier
(declared on
[`tolokaforge_models/__init__.py`](../tolokaforge_models/src/tolokaforge_models/__init__.py))
is a hard install-time constraint. The engine reads it at
[`tolokaforge.core.llm.presets`](../tolokaforge/core/llm/presets.py)
import via
[`_check_minimum_engine_version()`](../tolokaforge/core/model_data.py)
and refuses to boot when the installed engine version does not satisfy
the specifier — see
[`docs/LLM_LAYER.md` § "Startup validation"](LLM_LAYER.md#startup-validation).

A release that widens the floor (for example
`>=0.17,<0.18` → `>=0.18,<0.19`) forces every consumer to either upgrade
the engine wheel or downgrade the models wheel; users on the older
engine see a startup `RuntimeError` naming both versions. Land the
matching engine minor bump in the same release cycle, and call the
migration out in the CHANGELOG.

## See also

- [Standalone Runner Guide](STANDALONE_RUNNER.md#published-images) — the published
  image tag axis and how consumers pull the images.
- [`CONTRIBUTING.md`](../CONTRIBUTING.md) — Conventional Commits, the input the
  automated bump reads.
