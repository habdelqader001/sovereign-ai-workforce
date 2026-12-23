# Makes a code-signing certificate available on the machine that builds the Windows app, and prints its thumbprint, by which
# signtool finds it. Three ways, by what is in the environment:
#
#   -Test                  a certificate made on the spot. This machine trusts it, no other does: it shows that signing works.
#                          (-Trust <program> makes another machine of the same test trust it as well.)
#   WINDOWS_CERTIFICATE    a certificate with its key as a file (.pfx, base64) and WINDOWS_CERTIFICATE_PASSWORD
#   ESIGNER_USERNAME       a certificate of SSL.com whose key stays in their cloud (eSigner), with ESIGNER_PASSWORD and
#                          ESIGNER_TOTP_SECRET. ESIGNER_MODE is "product", or "sandbox" to try it with their demo account.
#
# Since 2023 no public authority hands out the key of a new code-signing certificate as a file, so a published version
# usually takes the last way. Another cloud service with an adapter for Windows' certificate store fits in the same place.
param([switch]$Test, [string]$Trust)
$ErrorActionPreference = "Stop"

if ($Trust) {
    $theirs = (Get-AuthenticodeSignature $Trust).SignerCertificate
    if ($theirs.Subject -ne "CN=Test build, O=Test build") { throw "$Trust is not signed with a test's certificate." }
    $store = [Security.Cryptography.X509Certificates.X509Store]::new("Root", "LocalMachine")
    $store.Open("ReadWrite"); $store.Add($theirs); $store.Close()
    return
}

if ($Test) {
    $made = New-SelfSignedCertificate -Type CodeSigningCert -Subject "CN=Test build, O=Test build" -CertStoreLocation Cert:\CurrentUser\My -NotAfter (Get-Date).AddDays(2)
    $file = Join-Path ([IO.Path]::GetTempPath()) "asaw-test.cer"
    Export-Certificate -Cert $made -FilePath $file | Out-Null
    Import-Certificate -FilePath $file -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
    Remove-Item $file
    return $made.Thumbprint
}

if ($env:WINDOWS_CERTIFICATE) {
    $file = Join-Path ([IO.Path]::GetTempPath()) "asaw-signing.pfx"
    try {
        [IO.File]::WriteAllBytes($file, [Convert]::FromBase64String($env:WINDOWS_CERTIFICATE))
        $secret = ConvertTo-SecureString $env:WINDOWS_CERTIFICATE_PASSWORD -AsPlainText -Force
        $found = Import-PfxCertificate -FilePath $file -CertStoreLocation Cert:\CurrentUser\My -Password $secret
    } finally {
        Remove-Item $file -ErrorAction SilentlyContinue
    }
    return ($found | Where-Object HasPrivateKey | Select-Object -First 1).Thumbprint
}

if ($env:ESIGNER_USERNAME) {
    # SSL.com's adapter: it puts the certificate into the store and asks their service for each signature
    $version, $sha = "1.1.2", "071ca52986795e7a00dfbd87cc5818d03af74daac32dfe32afd4171b676c4d13"
    $folder = Join-Path ([IO.Path]::GetTempPath()) "esigner"
    New-Item -ItemType Directory -Force $folder | Out-Null
    curl.exe -fsSL --proto "=https" -o "$folder\cka.zip" "https://github.com/SSLcom/eSignerCKA/releases/download/v$version/SSL.COM-eSigner-CKA_$version.zip"
    if ((Get-FileHash "$folder\cka.zip" -Algorithm SHA256).Hash -ne $sha) { throw "SSL.com's adapter is not the file this script expects." }
    Expand-Archive "$folder\cka.zip" "$folder\setup"
    $setup = Get-ChildItem "$folder\setup" -Recurse -Filter *.exe | Select-Object -First 1
    Start-Process $setup.FullName -ArgumentList "/CURRENTUSER /VERYSILENT /SUPPRESSMSGBOXES /DIR=`"$folder\cka`"" -Wait
    $tool = "$folder\cka\eSignerCKATool.exe"
    $mode = if ($env:ESIGNER_MODE) { $env:ESIGNER_MODE } else { "product" }
    & $tool config -mode $mode -user $env:ESIGNER_USERNAME -pass $env:ESIGNER_PASSWORD -totp $env:ESIGNER_TOTP_SECRET -key "$folder\master.key" -r | Out-Null
    & $tool unload | Out-Null
    & $tool load | Out-Null
    $found = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert | Select-Object -First 1
    if (-not $found) { throw "eSigner put no code-signing certificate into the store. Check the account's user name, password and TOTP secret." }
    return $found.Thumbprint
}

throw "There is no certificate to sign with: the environment windows-signing on GitHub holds none (packaging/windows/store_signing_secrets.sh)."
