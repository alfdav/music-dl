#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKFLOW="$ROOT/.github/workflows/build-desktop.yml"
PYINSTALLER_SPEC="$ROOT/tidaldl-py/build/pyinstaller/music-dl-server.spec"
CONTRIBUTING="$ROOT/CONTRIBUTING.md"
README="$ROOT/README.md"
INSTALL_DOC="$ROOT/docs/release/install-instructions.md"
GUI_JS_SOURCE="$ROOT/tidaldl-py/tests/gui_js_source.py"

[ -f "$WORKFLOW" ] || {
  echo "missing workflow: $WORKFLOW"
  exit 1
}

pass() { printf 'ok - %s\n' "$1"; }
fail() { printf 'not ok - %s\n' "$1"; exit 1; }

assert_contains() {
  local haystack="$1" needle="$2" label="$3"
  case "$haystack" in
    *"$needle"*) pass "$label" ;;
    *) fail "$label (missing=$needle)" ;;
  esac
}

workflow_contents="$(<"$WORKFLOW")"
pyinstaller_spec_contents="$(<"$PYINSTALLER_SPEC")"
contributing_contents="$(<"$CONTRIBUTING")"
readme_contents="$(<"$README")"
install_doc_contents="$(<"$INSTALL_DOC")"
gui_js_source_contents="$(<"$GUI_JS_SOURCE")"

assert_contains "$workflow_contents" "macos-15" "stable workflow builds macOS on arm64 runner"
assert_contains "$workflow_contents" "--bundles app,dmg" "stable workflow creates macOS updater archive and DMG"
assert_contains "$workflow_contents" 'APPLE_SIGNING_IDENTITY: "-"' "stable workflow ad-hoc signs macOS app bundle"
assert_contains "$workflow_contents" '"hardenedRuntime":false' "stable workflow keeps ad-hoc PyInstaller sidecar loadable"
assert_contains "$workflow_contents" "codesign --verify --deep --strict" "stable workflow verifies macOS bundle integrity"
assert_contains "$workflow_contents" "*.app.tar.gz" "stable workflow uploads macOS updater archive"
assert_contains "$workflow_contents" "*.app.tar.gz.sig" "stable workflow uploads macOS updater signature"
assert_contains "$workflow_contents" "*.dmg" "stable workflow uploads macOS DMG"
assert_contains "$workflow_contents" "*.msi.sig" "stable workflow preserves Windows updater signature"
assert_contains "$workflow_contents" "scripts/edge_channel.py manifest" "stable workflow generates multi-platform latest.json"
# The app announces a release as soon as it is public, so nothing may publish
# before every platform's files and latest.json are ready.
build_job="${workflow_contents%%  publish-manifest:*}"
publish_job="${workflow_contents#*  publish-manifest:}"
case "$build_job" in
  *action-gh-release*) fail "build jobs must not publish the release" ;;
  *) pass "build jobs do not publish the release" ;;
esac
assert_contains "$publish_job" "needs: [build]" "release waits for every platform build"
for asset in "*.AppImage" "*.AppImage.sig" "*.deb" "*.app.tar.gz" "*.app.tar.gz.sig" "*.dmg" "*.msi" "*.msi.sig"; do
  assert_contains "$publish_job" "artifacts/**/$asset"$'\n' "release publishes $asset"
done
assert_contains "$publish_job" "*.msi.sig"$'\n            latest.json' "release publishes latest.json with the binaries"
assert_contains "$workflow_contents" "python -m pytest tests/test_static_assets.py -q" "stable workflow verifies split static assets"
assert_contains "$gui_js_source_contents" 'read_text(encoding="utf-8")' "split static asset helper reads JavaScript as UTF-8"
assert_contains "$pyinstaller_spec_contents" "apps\", \"discord-bot" "PyInstaller spec locates Discord bot sources"
assert_contains "$pyinstaller_spec_contents" "\"discord-bot\"" "PyInstaller spec bundles Discord bot sources"

assert_contains "$contributing_contents" "Linux, macOS, and Windows binaries" "release docs describe cross-platform CI"
assert_contains "$contributing_contents" "darwin-aarch64" "release docs require macOS updater manifest platform"
assert_contains "$readme_contents" "Linux, macOS, and Windows releases are published via GitHub Actions" "README describes CI-published macOS releases"
assert_contains "$install_doc_contents" ".app.tar.gz" "release install docs list macOS updater archive"
