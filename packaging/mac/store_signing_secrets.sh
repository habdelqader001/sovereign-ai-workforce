#!/bin/bash
# Puts what is needed to sign the Mac app into the GitHub environment "mac-signing", from this Mac to GitHub
# directly. Run it yourself: it asks for the password and the ID without showing them, and prints none of them.
#
#     packaging/mac/store_signing_secrets.sh [certificate.p12] [AuthKey_XXXX.p8]
#
# Run it again when the certificate or the key is replaced. It needs `gh`, signed in as the repository's owner.
set -euo pipefail
repo="habdelqader001/sovereign-ai-workforce"; place="mac-signing"
stop() { echo; echo "Stopped: $1"; exit 1; }

certificate="${1:-$HOME/Downloads/certificate.p12}"
[ -f "$certificate" ] || stop "there is no $certificate. Name the exported .p12 file after the command."
if [ $# -ge 2 ]; then notary="$2"; else
  found=("$HOME"/Downloads/AuthKey_*.p8)
  [ ${#found[@]} -eq 1 ] || stop "there are ${#found[@]} AuthKey files in Downloads. Name the right one after the certificate."
  notary="${found[0]}"
fi
[ -f "$notary" ] || stop "there is no $notary. Download it from App Store Connect first."
key_id="$(basename "$notary" .p8)"; key_id="${key_id#AuthKey_}"
[[ "$key_id" =~ ^[A-Z0-9]{8,12}$ ]] || stop "the name of the .p8 file does not hold its key ID (AuthKey_<ID>.p8, as Apple names it)."
gh auth status >/dev/null 2>&1 || stop "gh is not signed in. Run: gh auth login"

echo "What you type or paste stays invisible."
printf 'Password of %s: ' "$(basename "$certificate")"; IFS= read -rs password; echo
names="$(/usr/bin/openssl pkcs12 -in "$certificate" -nokeys -clcerts -passin fd:3 3< <(printf %s "$password") 2>/dev/null | /usr/bin/openssl x509 -noout -subject 2>/dev/null)" \
  || stop "that password does not open the file, or the file holds no certificate with its private key."
case "$names" in *"Developer ID Application"*) ;; *) stop "the file holds no Developer ID Application certificate.";; esac
/usr/bin/openssl pkcs12 -in "$certificate" -nocerts -nodes -passin fd:3 3< <(printf %s "$password") 2>/dev/null | grep -q "PRIVATE KEY" \
  || stop "the file holds no private key. Export it again from My Certificates, with the arrow's key under it."
echo "ok    the certificate, its key and the password belong together"

printf 'Issuer ID (from App Store Connect, above the list of keys): '; IFS= read -rs issuer; echo
issuer="$(printf %s "$issuer" | tr -d '[:space:]')"
[[ "$issuer" =~ ^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$ ]] || stop "an issuer ID looks like 12345678-1234-1234-1234-123456789012."
if said="$(xcrun notarytool history --key "$notary" --key-id "$key_id" --issuer "$issuer" 2>&1)"; then echo "ok    Apple accepts the key"
else
  case "$said" in
    *401*|*403*|*nauthenticated*|*nauthorized*|*redential*|*greement*) stop "Apple does not accept the key: $(printf %s "$said" | tail -1 | cut -c1-300)";;
    *) echo "note  Apple could not be asked from here ($(printf %s "$said" | tail -1 | cut -c1-200)). GitHub will find out when it signs.";;
  esac
fi

gh api -X PUT "repos/$repo/environments/$place" --input - >/dev/null <<<'{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' \
  || stop "GitHub did not create the environment."
branches() { gh api "repos/$repo/environments/$place/deployment-branch-policies" -q '.branch_policies[].name'; }
[ "$(branches)" = main ] || gh api -X POST "repos/$repo/environments/$place/deployment-branch-policies" -f name=main >/dev/null || true
[ "$(branches)" = main ] || stop "the environment is not limited to the branch main. Nothing was stored."
echo "ok    the place \"$place\" on GitHub, for the branch main only"

put() { gh secret set "$1" --env "$place" --repo "$repo" >/dev/null || stop "GitHub did not take $1."; echo "ok    $1"; }
base64 -i "$certificate" | put MAC_CERTIFICATE
printf %s "$password" | put MAC_CERTIFICATE_PASSWORD
put MAC_NOTARY_KEY < "$notary"
printf %s "$key_id" | put MAC_NOTARY_KEY_ID
printf %s "$issuer" | put MAC_NOTARY_ISSUER
echo; echo "Done. Keep a copy of both files in a safe place and take them out of Downloads."
