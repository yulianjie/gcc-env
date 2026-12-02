#!/bin/sh
# gcc-env standalone installer: installs `ge` without a Python installation.
#
#   curl -fsSL https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.sh | sh
#
# Like uv's own installer, this script is self-contained.  It downloads a
# *pinned* CPython from python-build-standalone (the builds uv uses as well)
# and the gcc-env wheel from a GitHub Release, verifies both against a SHA-256
# digest before anything is extracted or installed, installs the wheel into
# that interpreter with its bundled pip (--no-index: gcc-env has no
# dependencies), and writes a launcher to $GE_INSTALL_DIR.
#
# Configuration is by environment variable only (the script is normally piped
# into sh, so it cannot take arguments):
#
#   GE_VERSION=latest|0.3.2|v0.3.2       Release to install (default: latest)
#   GE_INSTALL_DIR=~/.local/bin          Where the `ge` launcher goes
#   GE_STANDALONE_DIR=$GE_ROOT/standalone  Where the runtime lives
#   GE_WHEEL=./gcc_env-<version>-py3-none-any.whl   Install this wheel instead of downloading
#   GE_WHEEL_URL=... GE_WHEEL_SHA256=...  Fetch the wheel from a mirror (both required)
#   GE_PYTHON_ARCHIVE=./cpython-...-install_only.tar.gz  Use this CPython archive instead of downloading
#   GE_PYTHON_URL=... GE_PYTHON_SHA256=...  Fetch CPython from a mirror (both required)
#   GE_ALLOW_INSECURE_BOOTSTRAP_URL=1     Allow non-https:// override URLs (isolated networks)
#   GE_SSL_VERIFY=false                   Skip TLS certificate verification (self-signed intranet certs)
#   GE_CA_BUNDLE=~/corp-ca/ca-bundle.pem  Trust this PEM bundle instead of the system store
#   GE_FORCE=1                            Replace a launcher that this installer did not create
#
# Local files (GE_WHEEL, GE_PYTHON_ARCHIVE) are trusted as they are; the
# matching *_SHA256 variable verifies them when set.  Upgrade by running the
# installer again; uninstall by removing GE_STANDALONE_DIR and the launcher.
# Archives are still verified against their SHA-256 digests when TLS
# verification is skipped; only the identity of the server is then unproven.

set -eu

# ---- pinned runtime ---------------------------------------------------------
# python-build-standalone release and the CPython inside it; the hashes are
# the release's SHA256SUMS entries of the install_only archives.  Bump the tag,
# the version and every hash together, and keep install.ps1 in step (tests
# cross-check the two scripts).
#
#   https://github.com/astral-sh/python-build-standalone/releases
PYTHON_TAG="20261124"
PYTHON_VERSION="3.12.16"
PYTHON_RELEASES="https://github.com/astral-sh/python-build-standalone/releases/download"
GCC_ENV_RELEASES="https://github.com/yulianjie/gcc-env/releases"

python_sha256() {
	case "$1" in
		x86_64-unknown-linux-gnu) echo "6774c7f49ee21c1723f7ac91961a5bf9f3ee3ae6e4d82ff58bd358958b546461" ;;
		aarch64-unknown-linux-gnu) echo "2e6b3576f96d5b8861e4c265ea6db3d19eb24027bbd6c22f044544989444b20b" ;;
		x86_64-apple-darwin) echo "ccce24cfd3f56f62561d2c9480fcc567ca3a9bac68450cd73e11aeb631befa1f" ;;
		aarch64-apple-darwin) echo "431b99a9c2cdd37ad9b06e425be0e520d2dbce0552abe454257abef592fe3634" ;;
		*) echo "" ;;
	esac
}

# ---- output -----------------------------------------------------------------
if [ -t 2 ] && [ -z "${NO_COLOR:-}" ]; then
	C_OK=$(printf '\033[1;32m'); C_INFO=$(printf '\033[1;34m'); C_WARN=$(printf '\033[1;33m')
	C_ERR=$(printf '\033[1;31m'); C_DIM=$(printf '\033[2m'); C_OFF=$(printf '\033[0m')
else
	C_OK=""; C_INFO=""; C_WARN=""; C_ERR=""; C_DIM=""; C_OFF=""
fi
ok() { printf '%s\n' "${C_OK}ok${C_OFF} $*"; }
info() { printf '%s\n' "${C_INFO}i${C_OFF} $*"; }
warn() { printf '%s\n' "${C_WARN}!${C_OFF} $*"; }
hint() { printf '%s\n' "   ${C_DIM}$*${C_OFF}"; }
die() { printf '%s\n' "${C_ERR}x${C_OFF} $*" >&2; exit 1; }

# ---- platform ---------------------------------------------------------------
os="$(uname -s)"
arch="$(uname -m)"
case "$arch" in
	x86_64 | amd64) arch="x86_64" ;;
	aarch64 | arm64) arch="aarch64" ;;
	*) die "unsupported CPU architecture '$arch': gcc-env supports x86_64 and arm64 (aarch64)" ;;
esac
case "$os" in
	Linux)
		# The pinned builds need glibc; musl distributions (Alpine) cannot run
		# them, and conda-forge has no musl toolchain either.
		if ls /lib /usr/lib 2>/dev/null | grep -q '^ld-musl' || [ -e "/lib/ld-musl-$arch.so.1" ]; then
			die "musl-based distributions such as Alpine are not supported; use a glibc Linux distribution (or WSL)"
		fi
		triple="$arch-unknown-linux-gnu"
		;;
	Darwin)
		triple="$arch-apple-darwin"
		;;
	*)
		die "unsupported operating system '$os'. On Windows run install.ps1 in PowerShell (also from Git Bash or MSYS2)."
		;;
esac
info "installing gcc-env for $os $arch (standalone, no system Python needed)"

# ---- directories ------------------------------------------------------------
[ -n "${HOME:-}" ] || die "HOME is not set; pass GE_ROOT, GE_STANDALONE_DIR and GE_INSTALL_DIR explicitly"
GE_ROOT="${GE_ROOT:-$HOME/.ge}"
STANDALONE_DIR="${GE_STANDALONE_DIR:-$GE_ROOT/standalone}"
INSTALL_DIR="${GE_INSTALL_DIR:-${XDG_BIN_HOME:-$HOME/.local/bin}}"
# A leading ~ is not expanded when the variable was assigned with quotes.
expand_tilde() {
	case "$1" in
		"~") printf '%s\n' "$HOME" ;;
		"~"/*) printf '%s\n' "$HOME/${1#~/}" ;;
		*) printf '%s\n' "$1" ;;
	esac
}
STANDALONE_DIR="$(expand_tilde "$STANDALONE_DIR")"
INSTALL_DIR="$(expand_tilde "$INSTALL_DIR")"
DOWNLOADS="$GE_ROOT/cache/downloads"
PYTHON_MAJOR="${PYTHON_VERSION%%.*}"
PYTHON_MINOR="${PYTHON_VERSION#*.}"
PYTHON_MINOR="${PYTHON_MINOR%%.*}"

# ---- tools ------------------------------------------------------------------
if command -v curl >/dev/null 2>&1; then
	FETCH="curl"
elif command -v wget >/dev/null 2>&1; then
	FETCH="wget"
else
	die "curl or wget is required (neither is installed)"
fi
command -v tar >/dev/null 2>&1 || die "tar is required (not installed)"
if command -v sha256sum >/dev/null 2>&1; then
	SHA="sha256sum"
elif command -v shasum >/dev/null 2>&1; then
	SHA="shasum"
elif command -v openssl >/dev/null 2>&1; then
	SHA="openssl"
else
	die "sha256sum, shasum or openssl is required (none is installed)"
fi

# ---- TLS --------------------------------------------------------------------
# Intranets often serve GitHub mirrors or the wheel through a proxy with a
# self-signed certificate.  GE_CA_BUNDLE trusts an issuer; GE_SSL_VERIFY=false
# skips verification altogether (isolated networks only -- the SHA-256 pins
# above still hold, only the server's identity goes unproven).
tls_insecure=""
case "$(printf '%s' "${GE_SSL_VERIFY:-true}" | tr '[:upper:]' '[:lower:]')" in
	1 | true | yes | on) ;;
	0 | false | no | off)
		tls_insecure="1"
		warn "TLS certificate verification is disabled (GE_SSL_VERIFY=false)"
		;;
	*) die "GE_SSL_VERIFY must be true or false, got '${GE_SSL_VERIFY}'" ;;
esac
if [ -n "${GE_CA_BUNDLE:-}" ]; then
	GE_CA_BUNDLE="$(expand_tilde "$GE_CA_BUNDLE")"
	if [ -n "$tls_insecure" ]; then warn "GE_CA_BUNDLE is ignored because GE_SSL_VERIFY=false"
	elif [ ! -f "$GE_CA_BUNDLE" ]; then die "GE_CA_BUNDLE is not a file: $GE_CA_BUNDLE"
	else info "trusting the CA bundle $GE_CA_BUNDLE for TLS"; fi
fi

fetch() { # fetch URL DEST LABEL -- downloads to DEST.part and moves it into place
	url="$1" dest="$2"
	info "downloading $3"
	if [ "$FETCH" = "curl" ]; then
		# -f: an HTTP error must not be saved as the archive.  curl only shows
		# its progress meter when stderr is a terminal.
		set -- -fL --retry 3 --connect-timeout 15
		if [ -n "$tls_insecure" ]; then set -- "$@" -k
		elif [ -n "${GE_CA_BUNDLE:-}" ]; then set -- "$@" --cacert "$GE_CA_BUNDLE"; fi
		curl "$@" -o "$dest.part" "$url"
	else
		set -- -q --tries=3
		if [ -n "$tls_insecure" ]; then set -- "$@" --no-check-certificate
		elif [ -n "${GE_CA_BUNDLE:-}" ]; then set -- "$@" --ca-certificate "$GE_CA_BUNDLE"; fi
		wget "$@" -O "$dest.part" "$url"
	fi
	mv -f "$dest.part" "$dest"
}

sha256() { # sha256 FILE -> lowercase hex digest
	case "$SHA" in
		sha256sum) sha256sum "$1" | cut -d' ' -f1 ;;
		shasum) shasum -a 256 "$1" | cut -d' ' -f1 ;;
		openssl) openssl dgst -sha256 "$1" | awk '{print $NF}' ;;
	esac
}

is_sha256() { printf '%s\n' "$1" | grep -Eq '^[0-9a-f]{64}$'; }

verify() { # verify FILE EXPECTED LABEL HINT [keep]
	actual="$(sha256 "$1")"
	if [ "$actual" != "$2" ]; then
		if [ "${5:-}" = "keep" ]; then
			removed="The file was kept."
		else
			rm -f "$1"
			removed="The download is corrupt or tampered with and has been deleted."
		fi
		die "checksum mismatch for $3: expected $2, got $actual. $removed $4"
	fi
	ok "$3 verified (sha256 $2)"
}

check_url() { # check_url URL LABEL
	case "$1" in
		https://*) ;;
		*)
			if [ "${GE_ALLOW_INSECURE_BOOTSTRAP_URL:-}" = "1" ]; then
				warn "allowing non-https $2 URL ($1) because GE_ALLOW_INSECURE_BOOTSTRAP_URL=1"
			else
				die "refusing non-https $2 URL: $1 (use https://, or set GE_ALLOW_INSECURE_BOOTSTRAP_URL=1 on an isolated network)"
			fi
			;;
	esac
}

runtime_name_from() { # runtime_name_from PATH_OR_URL -> cpython-X.Y.Z+TAG-TRIPLE
	basename "$1" | sed -e 's/\.[a-z.]*$//' -e 's/-install_only$//'
}

runtime_ok() {
	[ -x "$PYTHON" ] && "$PYTHON" -I -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1
}

mkdir -p "$STANDALONE_DIR" "$DOWNLOADS" "$INSTALL_DIR"
tmp="$(mktemp -d "$STANDALONE_DIR/.tmp.XXXXXX")"
sums="$(mktemp "$STANDALONE_DIR/.sums.XXXXXX")"
trap 'rm -rf "$tmp" "$sums"' EXIT

# ---- CPython runtime --------------------------------------------------------
python_pinned="$(python_sha256 "$triple")"
python_source="pinned"
python_archive=""
python_url=""
python_sha=""
if [ -n "${GE_PYTHON_ARCHIVE:-}" ]; then
	python_source="archive"
	python_archive="$GE_PYTHON_ARCHIVE"
	[ -f "$python_archive" ] || die "GE_PYTHON_ARCHIVE does not exist: $python_archive"
	python_sha="${GE_PYTHON_SHA256:-}"
elif [ -n "${GE_PYTHON_URL:-}" ]; then
	python_source="url"
	[ -n "${GE_PYTHON_SHA256:-}" ] || die "GE_PYTHON_URL requires GE_PYTHON_SHA256 (the digest of the archive that URL serves)"
	check_url "$GE_PYTHON_URL" "CPython"
	python_url="$GE_PYTHON_URL"
	python_sha="$GE_PYTHON_SHA256"
else
	[ -n "$python_pinned" ] || die "no pinned CPython build for $triple"
	python_url="$PYTHON_RELEASES/$PYTHON_TAG/cpython-$PYTHON_VERSION+$PYTHON_TAG-$triple-install_only.tar.gz"
	python_sha="$python_pinned"
fi
python_sha="${python_sha#sha256:}"
if [ -n "$python_sha" ]; then
	is_sha256 "$python_sha" || die "GE_PYTHON_SHA256 must be a 64-character hexadecimal digest, got '$python_sha'"
fi
# An overridden archive names the runtime directory, so a mirror serving a
# different build never reuses the directory of the pinned one.
case "$python_source" in
	archive) RUNTIME_NAME="$(runtime_name_from "$python_archive")" ;;
	url) RUNTIME_NAME="$(runtime_name_from "$python_url")" ;;
	*) RUNTIME_NAME="cpython-$PYTHON_VERSION+$PYTHON_TAG-$triple" ;;
esac
RUNTIME_DIR="$STANDALONE_DIR/$RUNTIME_NAME"
PYTHON="$RUNTIME_DIR/bin/python3"

if runtime_ok; then
	info "using the existing CPython runtime in $RUNTIME_DIR"
else
	if [ -n "$python_archive" ]; then
		archive_path="$python_archive"
		if [ -n "$python_sha" ]; then
			verify "$archive_path" "$python_sha" "$(basename "$archive_path")" \
				"Update GE_PYTHON_SHA256, or unset it to trust the local archive." keep
		else
			warn "GE_PYTHON_ARCHIVE is a local file: installing it without a checksum"
		fi
	else
		archive_path="$DOWNLOADS/$(basename "$python_url")"
		if [ -f "$archive_path" ] && [ "$(sha256 "$archive_path")" = "$python_sha" ]; then
			ok "cached $(basename "$archive_path") verified (sha256 $python_sha)"
		else
			fetch "$python_url" "$archive_path" "$(basename "$python_url")"
			verify "$archive_path" "$python_sha" "$(basename "$archive_path")" \
				"Retry, or point GE_PYTHON_URL/GE_PYTHON_SHA256 at a mirror."
		fi
	fi
	rm -rf "$RUNTIME_DIR"
	# Extract into a scratch directory on the same filesystem and move it into
	# place, so an interrupted extraction never leaves a half-written runtime.
	tar -xzf "$archive_path" -C "$tmp" --strip-components=1
	mv "$tmp" "$RUNTIME_DIR"
	runtime_ok || die "the extracted interpreter at $PYTHON does not run"
	ok "CPython $PYTHON_VERSION installed at $RUNTIME_DIR"
fi

# ---- gcc-env wheel ----------------------------------------------------------
wheel=""
wheel_url=""
wheel_sha=""
if [ -n "${GE_WHEEL:-}" ]; then
	wheel="$GE_WHEEL"
	[ -f "$wheel" ] || die "GE_WHEEL does not exist: $wheel"
	case "$wheel" in
		*.whl) ;;
		*) die "GE_WHEEL must be a .whl file: $wheel" ;;
	esac
	wheel_sha="${GE_WHEEL_SHA256:-}"
elif [ -n "${GE_WHEEL_URL:-}" ]; then
	[ -n "${GE_WHEEL_SHA256:-}" ] || die "GE_WHEEL_URL requires GE_WHEEL_SHA256 (the digest of the wheel that URL serves)"
	check_url "$GE_WHEEL_URL" "wheel"
else
	version="${GE_VERSION:-latest}"
	case "$version" in
		latest) base="$GCC_ENV_RELEASES/latest/download" ;;
		v*) base="$GCC_ENV_RELEASES/download/$version" ;;
		*) base="$GCC_ENV_RELEASES/download/v$version" ;;
	esac
	# The release's SHA256SUMS names the wheel and its digest; it is fetched
	# over TLS like any release artifact, and the wheel itself is then checked.
	fetch "$base/SHA256SUMS" "$sums" "SHA256SUMS (gcc-env $version)"
	line="$(awk '/gcc_env-[0-9][0-9.]*-py3-none-any\.whl$/ { print; exit }' "$sums")"
	[ -n "$line" ] || die "no gcc_env wheel is listed in $base/SHA256SUMS"
	wheel_sha="${line%% *}"
	wheel_url="$base/${line##* }"
fi
wheel_sha="${wheel_sha#sha256:}"
if [ -n "$wheel_sha" ]; then
	is_sha256 "$wheel_sha" || die "GE_WHEEL_SHA256 must be a 64-character hexadecimal digest, got '$wheel_sha'"
fi
if [ -n "$wheel_url" ]; then
	wheel="$DOWNLOADS/$(basename "$wheel_url")"
	if [ -f "$wheel" ] && [ "$(sha256 "$wheel")" = "$wheel_sha" ]; then
		ok "cached $(basename "$wheel") verified (sha256 $wheel_sha)"
	else
		fetch "$wheel_url" "$wheel" "$(basename "$wheel_url")"
		verify "$wheel" "$wheel_sha" "$(basename "$wheel")" \
			"Retry, or point GE_WHEEL_URL/GE_WHEEL_SHA256 at a mirror."
	fi
elif [ -n "$wheel_sha" ]; then
	verify "$wheel" "$wheel_sha" "$(basename "$wheel")" \
		"Update GE_WHEEL_SHA256, or unset it to trust the local file." keep
fi

# ---- install ----------------------------------------------------------------
launcher="$INSTALL_DIR/ge"
if [ -e "$launcher" ] && ! grep -q 'gcc-env standalone installer' "$launcher" 2>/dev/null; then
	[ "${GE_FORCE:-}" = "1" ] || die "refusing to overwrite $launcher, which was not created by this installer (set GE_FORCE=1 to replace it)"
	warn "replacing $launcher because GE_FORCE=1"
fi

# Every direct invocation of the runtime uses -I so a stray PYTHONHOME or
# PYTHONPATH from another application cannot break the install (the launcher
# below does the same for ge itself).
if ! "$PYTHON" -I -m pip --version >/dev/null 2>&1; then
	info "bootstrapping pip"
	"$PYTHON" -I -m ensurepip --upgrade >/dev/null 2>&1 || die "pip is missing from this CPython build and ensurepip failed"
fi
info "installing $(basename "$wheel") into the runtime"
PIP_DISABLE_PIP_VERSION_CHECK=1 "$PYTHON" -I -m pip install --quiet --no-index --no-deps --force-reinstall \
	--no-warn-script-location "$wheel"

# The launcher isolates the interpreter (-I: no PYTHON* variables, user site or
# cwd on sys.path) so a broken conda/venv activation cannot break `ge` itself.
python_escaped="$(printf '%s' "$PYTHON" | sed 's/[\\"`$]/\\&/g')"
cat >"$launcher.tmp" <<EOF
#!/bin/sh
# Generated by the gcc-env standalone installer; run it again to upgrade.
exec "$python_escaped" -I -m gcc_env "\$@"
EOF
chmod 755 "$launcher.tmp"
mv -f "$launcher.tmp" "$launcher"

installed="$("$launcher" --version)" || die "the launcher at $launcher does not run"
"$PYTHON" -I - "$STANDALONE_DIR/install.json" "$RUNTIME_NAME" "$INSTALL_DIR" <<'EOF'
import datetime
import json
import sys

import gcc_env

dest, runtime, install_dir = sys.argv[1:4]
record = {
    "version": gcc_env.__version__,
    "python": runtime,
    "install_dir": install_dir,
    "installed_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(dest, "w", encoding="utf-8") as handle:
    json.dump(record, handle, indent=2)
    handle.write("\n")
EOF

# Drop runtimes left behind by an earlier installer with other pins.
for dir in "$STANDALONE_DIR"/cpython-*; do
	[ "$dir" = "$RUNTIME_DIR" ] || rm -rf "$dir"
done

ok "$installed installed (standalone, CPython $PYTHON_VERSION)"
hint "launcher:  $launcher"
hint "runtime:   $RUNTIME_DIR"
case ":$PATH:" in
	*":$INSTALL_DIR:"*) ;;
	*)
		warn "$INSTALL_DIR is not on PATH"
		hint "bash/zsh:  export PATH=\"$INSTALL_DIR:\$PATH\""
		hint "fish:      fish_add_path $INSTALL_DIR"
		;;
esac
info "next: ge setup   (upgrade: run this installer again; uninstall: rm -rf \"$STANDALONE_DIR\" \"$launcher\")"
