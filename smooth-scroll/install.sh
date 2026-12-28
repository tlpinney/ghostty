#!/bin/sh
# Install the freshly built app as "Ghostty Smooth" into its own versioned
# bundle and point builds/current at it. Never update a bundle that a running Ghostty uses:
# macOS kills the running process (Code Signature Invalid) when it pages
# in code that no longer matches the signature.
#
# Usage: smooth-scroll/install.sh   (after `zig build` and the xcodebuild step)
# Launch: builds/current/Contents/MacOS/ghostty
set -eu
cd "$(dirname "$0")/.."

src=macos/build/ReleaseLocal/Ghostty.app
rev=$(git rev-parse --short HEAD)
if ! git diff --quiet HEAD -- src; then rev="$rev-dirty-$(date +%H%M%S)"; fi
dest="builds/Ghostty-Smooth-$rev.app"
tmp="$dest.tmp"

# Own name, bundle id, and icon so the fork is distinct from the official
# Ghostty in the Dock, app switcher, and macOS permissions.
name="Ghostty Smooth"
bundle_id="com.tlpinney.ghostty-smooth"

trash() { if [ -e "$1" ]; then mv "$1" "$HOME/.Trash/$(basename "$1").$(date +%s)"; fi; }

mkdir -p builds
trash "$tmp"
cp -R "$src" "$tmp"
plist="$tmp/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $bundle_id" "$plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleName $name" "$plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleDisplayName $name" "$plist"
# The asset catalog icon would win over CFBundleIconFile; use the file.
/usr/libexec/PlistBuddy -c "Delete :CFBundleIconName" "$plist" 2>/dev/null || true
smooth-scroll/make-icon.py "$src/Contents/Resources/Ghostty.icns" "$tmp/Contents/Resources/Ghostty.icns"
# macOS ties permissions to the signature. Ad-hoc signatures differ for every
# build, so permissions are lost each time; a Developer ID certificate keeps
# them. Set SMOOTH_SIGN_IDENTITY to choose one, or to "-" for ad hoc.
identity="${SMOOTH_SIGN_IDENTITY:-$(security find-identity -v -p codesigning |
  awk '/"Developer ID Application:/ { print $2; exit }')}"
if [ -z "$identity" ]; then
  identity=-
  echo "no Developer ID certificate: signing ad hoc, permissions won't carry over"
fi
if ! msg=$(codesign --force --deep --timestamp=none --sign "$identity" "$tmp" 2>&1); then
  echo "$msg" >&2
  exit 1
fi
codesign --verify --deep --strict "$tmp"
trash "$dest"
mv "$tmp" "$dest"
ln -sfn "$(basename "$dest")" builds/current
# Let the Dock and Spotlight pick up the new name and icon.
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$dest" || true
echo "installed $dest"
