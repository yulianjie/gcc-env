# gcc-env standalone installer for Windows: installs `ge` without a Python installation.
#
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.ps1 | iex"
#
# Like uv's own installer, this script is self-contained.  It downloads a
# *pinned* CPython from python-build-standalone (the builds uv uses as well)
# and the gcc-env wheel from a GitHub Release, verifies both against a SHA-256
# digest before anything is extracted or installed, installs the wheel into
# that interpreter with its bundled pip (--no-index: gcc-env has no
# dependencies), and copies the pip-generated ge.exe launcher into GE_INSTALL_DIR.
#
# Configuration is by environment variable only (the script is normally piped
# into iex, so it cannot take arguments); the names match install.sh:
#
#   GE_VERSION=latest|0.3.2|v0.3.2       Release to install (default: latest)
#   GE_INSTALL_DIR=%USERPROFILE%\.local\bin   Where ge.exe goes
#   GE_STANDALONE_DIR=%GE_ROOT%\standalone     Where the runtime lives
#   GE_WHEEL=.\gcc_env-<version>-py3-none-any.whl   Install this wheel instead of downloading
#   GE_WHEEL_URL=... GE_WHEEL_SHA256=...  Fetch the wheel from a mirror (both required)
#   GE_PYTHON_ARCHIVE=.\cpython-...-install_only.tar.gz   Use this CPython archive instead of downloading
#   GE_PYTHON_URL=... GE_PYTHON_SHA256=...  Fetch CPython from a mirror (both required)
#   GE_ALLOW_INSECURE_BOOTSTRAP_URL=1     Allow non-https:// override URLs (isolated networks)
#   GE_SSL_VERIFY=false                   Skip TLS certificate verification (self-signed intranet certs)
#   GE_CA_BUNDLE=~\corp-ca\ca-bundle.pem  Trust this PEM bundle in addition to the Windows store
#   GE_FORCE=1                            Replace a launcher that this installer did not create
#
# Local files (GE_WHEEL, GE_PYTHON_ARCHIVE) are trusted as they are; the
# matching *_SHA256 variable verifies them when set.  Upgrade by running the
# installer again; uninstall by removing GE_STANDALONE_DIR and the launcher.
# Archives are still verified against their SHA-256 digests when TLS
# verification is skipped; only the identity of the server is then unproven.
#
# Errors are reported with `throw`, so `irm | iex` inside an interactive
# PowerShell window does not close it; in `powershell -c` it sets exit code 1.

$previousErrorAction = $ErrorActionPreference
$previousProgressPreference = $ProgressPreference
# The progress bar makes Invoke-WebRequest extremely slow on Windows PowerShell 5.1.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {

# ---- pinned runtime ---------------------------------------------------------
# python-build-standalone release and the CPython inside it; the hash is the
# release's SHA256SUMS entry of the install_only archive.  Bump the tag, the
# version and the hash together, and keep install.sh in step (tests
# cross-check the two scripts).
#
#   https://github.com/astral-sh/python-build-standalone/releases
$PythonTag = '20261124'
$PythonVersion = '3.12.16'
$PythonReleases = 'https://github.com/astral-sh/python-build-standalone/releases/download'
$GeReleases = 'https://github.com/yulianjie/gcc-env/releases'
$Triple = 'x86_64-pc-windows-msvc'
$PythonSha256 = '8152ff5b6c6c044ddbbaa3531dda59cb9ce5bd6cb670d4c9ac2e3ab91afa8778'

# ---- output -----------------------------------------------------------------
function Ok($message) { Write-Host 'ok ' -ForegroundColor Green -NoNewline; Write-Host $message }
function Info($message) { Write-Host 'i  ' -ForegroundColor Blue -NoNewline; Write-Host $message }
function Warn($message) { Write-Host '!  ' -ForegroundColor Yellow -NoNewline; Write-Host $message }
function Hint($message) { Write-Host "   $message" -ForegroundColor DarkGray }
function Die($message) {
	Write-Host "x  $message" -ForegroundColor Red
	throw "gcc-env installer: $message"
}

# ---- helpers ----------------------------------------------------------------
function Fetch($url, $destination, $label) {
	Info "downloading $label"
	$part = "$destination.part"
	try {
		if ($tlsPolicy -and ($PSVersionTable.PSVersion.Major -ge 6)) {
			# PowerShell 7's Invoke-WebRequest ignores the ServicePointManager
			# callback (see the TLS section), so the policy rides on an
			# HttpClient of our own; SocketsHttpHandler keeps the system proxy
			# and protocol defaults that Invoke-WebRequest uses as well.
			$handler = New-Object System.Net.Http.SocketsHttpHandler
			$handler.SslOptions.RemoteCertificateValidationCallback = [GeTlsPolicy]::Callback()
			$client = [System.Net.Http.HttpClient]::new($handler)
			$client.Timeout = [System.Threading.Timeout]::InfiniteTimeSpan
			try {
				$response = $client.GetAsync($url).GetAwaiter().GetResult()
				try {
					if (-not $response.IsSuccessStatusCode) { throw "HTTP error $([int]$response.StatusCode)" }
					$stream = $response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
					try {
						$file = [System.IO.File]::Create($part)
						try { $stream.CopyTo($file) } finally { $file.Dispose() }
					}
					finally { $stream.Dispose() }
				}
				finally { $response.Dispose() }
			}
			finally { $client.Dispose() }
		}
		else {
			Invoke-WebRequest -Uri $url -OutFile $part -UseBasicParsing
		}
		Move-Item -Force -LiteralPath $part -Destination $destination
	}
	catch { Remove-Item -Force -LiteralPath $part -ErrorAction SilentlyContinue; Die "failed to download ${label}: $($_.Exception.Message)" }
}
function Get-Sha256($file) {
	# Deliberately .NET rather than Get-FileHash: that cmdlet is a script
	# function in a module, and Windows PowerShell 5.1 started from PowerShell 7
	# inherits a PSModulePath that cannot auto-load it.
	$algorithm = [System.Security.Cryptography.SHA256]::Create()
	$stream = [System.IO.File]::OpenRead($file)
	try { return ([System.BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
	finally { $stream.Dispose(); $algorithm.Dispose() }
}
function Test-Sha256($value) { return ($value -match '^[0-9a-f]{64}$') }
function Assert-Sha256($value, $name) {
	$value = $value.ToLowerInvariant() -replace '^sha256:', ''
	if (-not (Test-Sha256 $value)) { Die "${name} must be a 64-character hexadecimal digest, got '$value'" }
	return $value
}
function Assert-Checksum($file, $expected, $label, $hint, $keep) {
	$actual = Get-Sha256 $file
	if ($actual -ne $expected) {
		if ($keep) { $removed = 'The file was kept.' }
		else { Remove-Item -Force -LiteralPath $file -ErrorAction SilentlyContinue; $removed = 'The download is corrupt or tampered with and has been deleted.' }
		Die "checksum mismatch for ${label}: expected $expected, got $actual. $removed $hint"
	}
	Ok "$label verified (sha256 $expected)"
}
function Assert-Https($url, $label) {
	if (-not $url.StartsWith('https://')) {
		if ($env:GE_ALLOW_INSECURE_BOOTSTRAP_URL -eq '1') { Warn "allowing non-https ${label} URL ($url) because GE_ALLOW_INSECURE_BOOTSTRAP_URL=1" }
		else { Die "refusing non-https ${label} URL: $url (use https://, or set GE_ALLOW_INSECURE_BOOTSTRAP_URL=1 on an isolated network)" }
	}
}
# Runs a program without showing or capturing its output in the PowerShell
# error stream (Windows PowerShell turns native stderr into terminating
# errors when it is redirected while ErrorActionPreference is Stop).
function Invoke-Quiet($file, $arguments) {
	$startInfo = New-Object System.Diagnostics.ProcessStartInfo
	$startInfo.FileName = $file
	$startInfo.Arguments = $arguments
	$startInfo.UseShellExecute = $false
	$startInfo.RedirectStandardOutput = $true
	$startInfo.RedirectStandardError = $true
	$startInfo.CreateNoWindow = $true
	try { $process = [System.Diagnostics.Process]::Start($startInfo) } catch { return -1 }
	$null = $process.StandardOutput.ReadToEnd()
	$null = $process.StandardError.ReadToEnd()
	$process.WaitForExit()
	return $process.ExitCode
}
function Get-RuntimeName($pathOrUrl) {
	# cpython-3.12.16+20261124-<triple>-install_only.tar.gz -> cpython-3.12.16+20261124-<triple>
	$name = [System.IO.Path]::GetFileName(($pathOrUrl -split '\?')[0])
	return ($name -replace '\.(tar\.gz|tgz|zip)$', '' -replace '-install_only$', '')
}
function Expand-Tilde($path) {
	if ($path -eq '~') { return $UserProfile }
	if ($path.StartsWith('~/') -or $path.StartsWith('~\')) { return (Join-Path $UserProfile $path.Substring(2)) }
	return $path
}
function Test-OnPath($pathValue, $directory) {
	foreach ($entry in ($pathValue -split ';')) {
		if ($entry.Trim().TrimEnd('\') -ieq $directory.TrimEnd('\')) { return $true }
	}
	return $false
}

# ---- platform ---------------------------------------------------------------
$architecture = $null
try { $architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() } catch { }
if (-not $architecture) {
	$architecture = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
}
if ($architecture -notin @('X64', 'AMD64')) {
	Die "unsupported Windows architecture '$architecture': gcc-env supports x86_64 only (use WSL for Linux toolchains on Windows on ARM)"
}
if (-not (Get-Command tar -ErrorAction SilentlyContinue)) {
	Die 'tar.exe is required (Windows 10 1803+ / Windows Server 2019+). On older Windows install with: pip install gcc-env'
}
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }
Info "installing gcc-env for Windows x86_64 (standalone, no Python installation needed)"

# ---- TLS --------------------------------------------------------------------
# Intranets often serve GitHub mirrors or the wheel through a proxy with a
# self-signed certificate.  GE_CA_BUNDLE trusts an issuer; GE_SSL_VERIFY=false
# skips verification altogether (isolated networks only -- the SHA-256 pins
# above still hold, only the server's identity goes unproven).
$sslVerify = "$($env:GE_SSL_VERIFY)".Trim().ToLowerInvariant()
$insecureTls = $sslVerify -in @('0', 'false', 'no', 'off')
if (-not $insecureTls -and $sslVerify -notin @('', '1', 'true', 'yes', 'on')) {
	Die "GE_SSL_VERIFY must be true or false, got '$($env:GE_SSL_VERIFY)'"
}
if ($insecureTls) { Warn 'TLS certificate verification is disabled (GE_SSL_VERIFY=false)' }
# The PEM blocks of GE_CA_BUNDLE are decoded by hand so this also runs on
# Windows PowerShell 5.1, which has no PEM parser.
$caCertificates = New-Object System.Collections.Generic.List[System.Security.Cryptography.X509Certificates.X509Certificate2]
if ($env:GE_CA_BUNDLE) {
	$caBundle = Expand-Tilde $env:GE_CA_BUNDLE
	if ($insecureTls) { Warn 'GE_CA_BUNDLE is ignored because GE_SSL_VERIFY=false' }
	elseif (-not (Test-Path -LiteralPath $caBundle -PathType Leaf)) { Die "GE_CA_BUNDLE is not a file: $caBundle" }
	else {
		$pattern = '-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----'
		foreach ($block in [regex]::Matches([System.IO.File]::ReadAllText($caBundle), $pattern, 'Singleline')) {
			$caCertificates.Add([System.Security.Cryptography.X509Certificates.X509Certificate2]::new([Convert]::FromBase64String(($block.Groups[1].Value -replace '\s', ''))))
		}
		if ($caCertificates.Count -eq 0) { Die "GE_CA_BUNDLE contains no PEM certificates: $caBundle" }
		Info "trusting the CA bundle $caBundle for TLS"
	}
}
# .NET calls the certificate validation callback on a worker thread, where no
# PowerShell script can run, so the policy is a tiny compiled helper.  Windows
# PowerShell 5.1 (Invoke-WebRequest over HttpWebRequest) reads it through
# ServicePointManager; PowerShell 7 (Invoke-WebRequest over HttpClient) ignores
# that callback and only offers the all-or-nothing -SkipCertificateCheck, so
# Fetch builds its own HttpClient there and hands it the same helper.
$tlsPolicy = $insecureTls -or $caCertificates.Count -gt 0
if ($tlsPolicy) {
	Add-Type -TypeDefinition @'
using System;
using System.Net;
using System.Net.Security;
using System.Security.Cryptography.X509Certificates;
public static class GeTlsPolicy {
	public static X509Certificate2[] Trusted = new X509Certificate2[0];
	public static bool AcceptAny = false;
	public static bool Validate(object sender, X509Certificate certificate, X509Chain chain, SslPolicyErrors errors) {
		if (AcceptAny || errors == SslPolicyErrors.None) return true;
		if (Trusted.Length == 0 || (errors & SslPolicyErrors.RemoteCertificateNameMismatch) != 0) return false;
		// Rebuild the chain with the bundle as extra store.  AllowUnknownCertificateAuthority
		// makes the build tolerate *any* root, so the trust anchor is checked below; private
		// CAs rarely publish CRLs, so the rebuilt chain is not revoked-checked.
		chain.ChainPolicy.ExtraStore.AddRange(Trusted);
		chain.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
		chain.ChainPolicy.VerificationFlags |= X509VerificationFlags.AllowUnknownCertificateAuthority;
		if (!chain.Build(new X509Certificate2(certificate)) || chain.ChainElements.Count == 0) return false;
		X509Certificate2 root = chain.ChainElements[chain.ChainElements.Count - 1].Certificate;
		foreach (X509Certificate2 trusted in Trusted) {
			if (trusted.Thumbprint == root.Thumbprint) return true;
		}
		return false;
	}
	// Windows PowerShell 5.1 does not turn a static method into a delegate by itself.
	public static RemoteCertificateValidationCallback Callback() { return Validate; }
}
'@
	[GeTlsPolicy]::AcceptAny = $insecureTls
	[GeTlsPolicy]::Trusted = $caCertificates.ToArray()
	[Net.ServicePointManager]::ServerCertificateValidationCallback = [GeTlsPolicy]::Callback()
}

# ---- directories ------------------------------------------------------------
$UserProfile = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
$GeRoot = if ($env:GE_ROOT) { $env:GE_ROOT } else { Join-Path $UserProfile '.ge' }
$StandaloneDir = Expand-Tilde $(if ($env:GE_STANDALONE_DIR) { $env:GE_STANDALONE_DIR } else { Join-Path $GeRoot 'standalone' })
$InstallDir = Expand-Tilde $(if ($env:GE_INSTALL_DIR) { $env:GE_INSTALL_DIR } else { Join-Path $UserProfile '.local\bin' })
$Downloads = Join-Path $GeRoot 'cache\downloads'
New-Item -ItemType Directory -Force -Path $StandaloneDir, $Downloads, $InstallDir | Out-Null

# ---- CPython runtime --------------------------------------------------------
$pythonSource = 'pinned'
$pythonArchive = $null
$pythonUrl = $null
$pythonSha = $null
if ($env:GE_PYTHON_ARCHIVE) {
	$pythonSource = 'archive'
	$pythonArchive = $env:GE_PYTHON_ARCHIVE
	if (-not (Test-Path -LiteralPath $pythonArchive -PathType Leaf)) { Die "GE_PYTHON_ARCHIVE does not exist: $pythonArchive" }
	if ($env:GE_PYTHON_SHA256) { $pythonSha = Assert-Sha256 $env:GE_PYTHON_SHA256 'GE_PYTHON_SHA256' }
}
elseif ($env:GE_PYTHON_URL) {
	$pythonSource = 'url'
	if (-not $env:GE_PYTHON_SHA256) { Die 'GE_PYTHON_URL requires GE_PYTHON_SHA256 (the digest of the archive that URL serves)' }
	Assert-Https $env:GE_PYTHON_URL 'CPython'
	$pythonUrl = $env:GE_PYTHON_URL
	$pythonSha = Assert-Sha256 $env:GE_PYTHON_SHA256 'GE_PYTHON_SHA256'
}
else {
	$pythonUrl = "$PythonReleases/$PythonTag/cpython-$PythonVersion+$PythonTag-$Triple-install_only.tar.gz"
	$pythonSha = $PythonSha256
}
# An overridden archive names the runtime directory, so a mirror serving a
# different build never reuses the directory of the pinned one.
$RuntimeName = switch ($pythonSource) {
	'archive' { Get-RuntimeName $pythonArchive }
	'url' { Get-RuntimeName $pythonUrl }
	default { "cpython-$PythonVersion+$PythonTag-$Triple" }
}
$RuntimeDir = Join-Path $StandaloneDir $RuntimeName
$Python = Join-Path $RuntimeDir 'python.exe'

function Test-Runtime {
	if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { return $false }
	return ((Invoke-Quiet $Python '-I -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"') -eq 0)
}

if (Test-Runtime) {
	Info "using the existing CPython runtime in $RuntimeDir"
}
else {
	if ($pythonArchive) {
		$archivePath = $pythonArchive
		if ($pythonSha) { Assert-Checksum $archivePath $pythonSha (Split-Path -Leaf $archivePath) 'Update GE_PYTHON_SHA256, or unset it to trust the local archive.' $true }
		else { Warn 'GE_PYTHON_ARCHIVE is a local file: installing it without a checksum' }
	}
	else {
		$archivePath = Join-Path $Downloads ([System.IO.Path]::GetFileName($pythonUrl))
		if ((Test-Path -LiteralPath $archivePath) -and ((Get-Sha256 $archivePath) -eq $pythonSha)) {
			Ok "$([System.IO.Path]::GetFileName($archivePath)) cached and verified (sha256 $pythonSha)"
		}
		else {
			Fetch $pythonUrl $archivePath ([System.IO.Path]::GetFileName($pythonUrl))
			Assert-Checksum $archivePath $pythonSha ([System.IO.Path]::GetFileName($archivePath)) 'Retry, or point GE_PYTHON_URL/GE_PYTHON_SHA256 at a mirror.' $false
		}
	}
	# Extract into a scratch directory on the same volume and move it into
	# place, so an interrupted extraction never leaves a half-written runtime.
	$scratch = Join-Path $StandaloneDir ('.tmp.' + [Guid]::NewGuid().ToString('N'))
	New-Item -ItemType Directory -Force -Path $scratch | Out-Null
	try {
		& tar -xzf $archivePath -C $scratch --strip-components=1
		if ($LASTEXITCODE -ne 0) { Die "tar could not extract $archivePath (exit code $LASTEXITCODE)" }
		if (Test-Path -LiteralPath $RuntimeDir) {
			Remove-Item -Recurse -Force -LiteralPath $RuntimeDir -ErrorAction SilentlyContinue
			if (Test-Path -LiteralPath $RuntimeDir) { Die "cannot replace ${RuntimeDir}: a process is still using it (close every ge or Python from that directory and retry)" }
		}
		Move-Item -LiteralPath $scratch -Destination $RuntimeDir
	}
	finally {
		if (Test-Path -LiteralPath $scratch) { Remove-Item -Recurse -Force -LiteralPath $scratch -ErrorAction SilentlyContinue }
	}
	if (-not (Test-Runtime)) { Die "the extracted interpreter at $Python does not run" }
	Ok "CPython $PythonVersion installed at $RuntimeDir"
}

# Isolate the runtime the way CPython's embeddable distributions do: with a
# python._pth beside python.exe, every invocation -- pip, the launcher, ge
# itself -- ignores PYTHONHOME/PYTHONPATH and the user site, so a stray
# PYTHONHOME from another application cannot break this install.  `-I` alone
# cannot reach the launcher, because pip's ge.exe starts the interpreter
# without flags.  Written on every run, so runtimes from older installers get
# it as well.
$major, $minor = $PythonVersion.Split('.')[0..1]
$pth = "python$major$minor.zip`nDLLs`nLib`nLib/site-packages`nimport site`n"
[System.IO.File]::WriteAllText((Join-Path $RuntimeDir 'python._pth'), $pth, [System.Text.Encoding]::ASCII)

# ---- gcc-env wheel ----------------------------------------------------------
$wheel = $null
$wheelUrl = $null
$wheelSha = $null
if ($env:GE_WHEEL) {
	$wheel = $env:GE_WHEEL
	if (-not (Test-Path -LiteralPath $wheel -PathType Leaf)) { Die "GE_WHEEL does not exist: $wheel" }
	if (-not $wheel.EndsWith('.whl')) { Die "GE_WHEEL must be a .whl file: $wheel" }
	if ($env:GE_WHEEL_SHA256) { $wheelSha = Assert-Sha256 $env:GE_WHEEL_SHA256 'GE_WHEEL_SHA256' }
}
elseif ($env:GE_WHEEL_URL) {
	if (-not $env:GE_WHEEL_SHA256) { Die 'GE_WHEEL_URL requires GE_WHEEL_SHA256 (the digest of the wheel that URL serves)' }
	Assert-Https $env:GE_WHEEL_URL 'wheel'
	$wheelUrl = $env:GE_WHEEL_URL
	$wheelSha = Assert-Sha256 $env:GE_WHEEL_SHA256 'GE_WHEEL_SHA256'
}
else {
	$version = if ($env:GE_VERSION) { $env:GE_VERSION } else { 'latest' }
	if ($version -eq 'latest') { $base = "$GeReleases/latest/download" }
	elseif ($version.StartsWith('v')) { $base = "$GeReleases/download/$version" }
	else { $base = "$GeReleases/download/v$version" }
	# The release's SHA256SUMS names the wheel and its digest; it is fetched
	# over TLS like any release artifact, and the wheel itself is then checked.
	$sums = Join-Path ([System.IO.Path]::GetTempPath()) ('gcc-env-SHA256SUMS-' + [Guid]::NewGuid().ToString('N'))
	try {
		Fetch "$base/SHA256SUMS" $sums "SHA256SUMS (gcc-env $version)"
		$line = Get-Content -LiteralPath $sums | Where-Object { $_ -match 'gcc_env-[0-9][0-9.]*-py3-none-any\.whl$' } | Select-Object -First 1
		if (-not $line) { Die "no gcc_env wheel is listed in $base/SHA256SUMS" }
		$parts = $line -split '\s+', 2
		$wheelSha = Assert-Sha256 $parts[0] 'SHA256SUMS entry'
		$wheelUrl = "$base/$($parts[1])"
	}
	finally { Remove-Item -Force -LiteralPath $sums -ErrorAction SilentlyContinue }
}
if ($wheelUrl) {
	$wheelName = [System.IO.Path]::GetFileName($wheelUrl)
	$wheel = Join-Path $Downloads $wheelName
	if ((Test-Path -LiteralPath $wheel) -and ((Get-Sha256 $wheel) -eq $wheelSha)) {
		Ok "$wheelName cached and verified (sha256 $wheelSha)"
	}
	else {
		Fetch $wheelUrl $wheel $wheelName
		Assert-Checksum $wheel $wheelSha $wheelName 'Retry, or point GE_WHEEL_URL/GE_WHEEL_SHA256 at a mirror.' $false
	}
}
elseif ($wheelSha) {
	Assert-Checksum $wheel $wheelSha (Split-Path -Leaf $wheel) 'Update GE_WHEEL_SHA256, or unset it to trust the local file.' $true
}

# ---- install ----------------------------------------------------------------
$launcher = Join-Path $InstallDir 'ge.exe'
$receipt = Join-Path $StandaloneDir 'install.json'
# Never replace a ge.exe that another tool (pip, uv tool, pipx) put there.
if ((Test-Path -LiteralPath $launcher) -and -not (Test-Path -LiteralPath $receipt) -and ($env:GE_FORCE -ne '1')) {
	Die "refusing to overwrite $launcher, which was not created by this installer (set GE_FORCE=1 to replace it)"
}
if ((Invoke-Quiet $Python '-I -m pip --version') -ne 0) {
	Info 'bootstrapping pip'
	if ((Invoke-Quiet $Python '-I -m ensurepip --upgrade') -ne 0) { Die 'pip is missing from this CPython build and ensurepip failed' }
}
Info "installing $(Split-Path -Leaf $wheel) into the runtime"
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
& $Python -I -m pip install --quiet --no-index --no-deps --force-reinstall --no-warn-script-location $wheel
if ($LASTEXITCODE -ne 0) { Die "pip could not install $(Split-Path -Leaf $wheel)" }

# pip writes a real launcher executable whose shebang names this interpreter
# by absolute path, so it keeps working from any directory.
$pipLauncher = Join-Path $RuntimeDir 'Scripts\ge.exe'
if (-not (Test-Path -LiteralPath $pipLauncher)) { Die "pip did not create $pipLauncher" }
try { Copy-Item -LiteralPath $pipLauncher -Destination $launcher -Force }
catch { Die "could not write $launcher ($($_.Exception.Message)); close every running ge and retry" }

$installed = & $launcher --version
if ($LASTEXITCODE -ne 0) { Die "the launcher at $launcher does not run" }
$receiptScript = @'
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
'@
$receiptScript | & $Python -I - $receipt $RuntimeName $InstallDir

# Drop runtimes left behind by an earlier installer with other pins.
foreach ($directory in (Get-ChildItem -LiteralPath $StandaloneDir -Directory -Filter 'cpython-*')) {
	if ($directory.FullName -eq $RuntimeDir) { continue }
	Remove-Item -Recurse -Force -LiteralPath $directory.FullName -ErrorAction SilentlyContinue
	if (Test-Path -LiteralPath $directory.FullName) { Warn "could not remove the previous runtime $($directory.FullName); delete it after closing ge" }
}

Ok "$installed installed (standalone, CPython $PythonVersion)"
Hint "launcher:  $launcher"
Hint "runtime:   $RuntimeDir"
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not ((Test-OnPath $env:Path $InstallDir) -or (Test-OnPath $userPath $InstallDir))) {
	Warn "$InstallDir is not on PATH"
	Hint "add it for future sessions:  [Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path', 'User') + ';$InstallDir', 'User')"
}
Info "next: ge setup   (upgrade: run this installer again; uninstall: Remove-Item -Recurse -Force '$StandaloneDir', '$launcher')"

}
finally {
	$ErrorActionPreference = $previousErrorAction
	$ProgressPreference = $previousProgressPreference
}
