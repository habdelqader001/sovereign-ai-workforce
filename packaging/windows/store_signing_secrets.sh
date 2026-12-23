#!/bin/bash
# Puts what is needed to sign the Windows app into the GitHub environment "windows-signing", from this computer to GitHub
# directly. Run it yourself: it asks for passwords without showing them, and prints none of them.
#
#     packaging/windows/store_signing_secrets.sh                     a certificate of SSL.com whose key stays in their cloud (eSigner)
#     packaging/windows/store_signing_secrets.sh certificate.pfx     a certificate with its key as a file
#
# Run it again when the certificate or the account changes. It needs `gh`, signed in as the repository's owner.
set -euo pipefail
repo="habdelqader001/sovereign-ai-workforce"; place="windows-signing"
stop() { echo; echo "Stopped: $1"; exit 1; }
ask() { printf '%s: ' "$1"; IFS= read -rs "$2"; echo; [ -n "${!2}" ] || stop "nothing was entered."; }

gh auth status >/dev/null 2>&1 || stop "gh is not signed in. Run: gh auth login"
certificate="${1:-}"
echo "What you type or paste stays invisible."
if [ -n "$certificate" ]; then
  [ -f "$certificate" ] || stop "there is no $certificate."
  ask "Password of $(basename "$certificate")" password
  inside="$(/usr/bin/openssl pkcs12 -in "$certificate" -nokeys -clcerts -passin fd:3 3< <(printf %s "$password") 2>/dev/null)" \
    || stop "that password does not open the file."
  printf %s "$inside" | /usr/bin/openssl x509 -noout -text 2>/dev/null | grep -q "Code Signing" || stop "the file holds no certificate for signing code."
  /usr/bin/openssl pkcs12 -in "$certificate" -nocerts -nodes -passin fd:3 3< <(printf %s "$password") 2>/dev/null | grep -q "PRIVATE KEY" \
    || stop "the file holds no private key. Export the certificate again together with its key."
  printf %s "$inside" | /usr/bin/openssl x509 -noout -checkend 604800 >/dev/null 2>&1 || stop "the certificate has expired, or does within a week."
  echo "ok    $(printf %s "$inside" | /usr/bin/openssl x509 -noout -subject)"
else
  printf 'User name at SSL.com: '; IFS= read -r user; [ -n "$user" ] || stop "nothing was entered."
  ask "Password at SSL.com" password
  ask "TOTP secret of the certificate (shown once, below the QR code, when eSigner is set up)" totp
  [[ "$totp" =~ ^[A-Za-z0-9+/=]{16,}$ ]] || stop "that does not look like a TOTP secret. It is the long text, not one of the six-digit codes."
fi

gh api -X PUT "repos/$repo/environments/$place" --input - >/dev/null <<<'{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' \
  || stop "GitHub did not create the environment."
branches() { gh api "repos/$repo/environments/$place/deployment-branch-policies" -q '.branch_policies[].name'; }
[ "$(branches)" = main ] || gh api -X POST "repos/$repo/environments/$place/deployment-branch-policies" -f name=main >/dev/null || true
[ "$(branches)" = main ] || stop "the environment is not limited to the branch main. Nothing was stored."
echo "ok    the place \"$place\" on GitHub, for the branch main only"

put() { gh secret set "$1" --env "$place" --repo "$repo" >/dev/null || stop "GitHub did not take $1."; echo "ok    $1"; }
drop() { gh secret delete "$1" --env "$place" --repo "$repo" >/dev/null 2>&1 || true; }                # one certificate at a time
if [ -n "$certificate" ]; then
  base64 -i "$certificate" | put WINDOWS_CERTIFICATE
  printf %s "$password" | put WINDOWS_CERTIFICATE_PASSWORD
  for name in ESIGNER_USERNAME ESIGNER_PASSWORD ESIGNER_TOTP_SECRET; do drop "$name"; done
else
  printf %s "$user" | put ESIGNER_USERNAME
  printf %s "$password" | put ESIGNER_PASSWORD
  printf %s "$totp" | put ESIGNER_TOTP_SECRET
  for name in WINDOWS_CERTIFICATE WINDOWS_CERTIFICATE_PASSWORD; do drop "$name"; done
fi
echo; echo "Done. Next: gh workflow run windows-app.yml --ref main -f signed=true"
