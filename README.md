# Concinnity dependencies

Third-party tools that upstream publishes no build of for some platform, built
from a pinned source commit and released here for `concinnity vendor` to download.

| Component | Release | Hosts | Source |
| --------- | ------- | ----- | ------ |
| `dxc` | 1.9.2607 | macos-aarch64 | [DirectXShaderCompiler](https://github.com/microsoft/DirectXShaderCompiler) `0d3ee6b5` |
| `tint` | 2026.11.30 | linux-x86_64, macos-aarch64 | [Dawn](https://github.com/google/dawn) `edffdfe2` |

Each component version is its own release, tagged `<name>-<release>`, holding
one `<name>-<release>-<os>-<arch>.tar.xz` per host and a `SHA256SUMS.txt`. The
CLI pins every archive's sha256, so a release is never edited after it is
published. To change a build, bump the component's release.

The workflow refuses to rebuild a tag that already has a release, but only
GitHub's immutable releases stop an asset from being replaced by hand. Turn
that on once under Settings, General, Releases.

## Releasing a component

1. Set the component's `release` and `commit` in `build.py`.
2. Run the **Build** workflow (Actions, Build, Run workflow) for it. It builds
   on each host, then creates the release.
3. In the concinnity repository, update the component's release in
   `crates/concinnity-cli/src/vendor/tools.rs`, and the sha256 of each archive
   from the release's `SHA256SUMS.txt`.

## Building locally

```sh
python build.py dxc
```

Needs git, CMake, Ninja and a C++ toolchain. It writes the archive to `dist/`
and prints its sha256. A local build is for testing. Only the workflow's
archives are pinned.

## Licenses

The build scripts here are under the MIT license in `LICENSE`. Each archive
carries its upstream's license and notice files under its top-level directory.
