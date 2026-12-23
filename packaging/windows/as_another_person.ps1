# Runs a command as a new person on this machine who is no administrator and has a space and a letter that is not English
# in the name, as many have. For GitHub's machines: it adds a local account and does not remove it.
#
#     packaging/windows/as_another_person.ps1 python packaging/windows/check_app.py dist/Sovereign-AI-Workforce-Setup.exe
param([Parameter(Mandatory)][string]$Program, [Parameter(ValueFromRemainingArguments)][string[]]$Rest)
$ErrorActionPreference = "Stop"
$name = "Jane D$([char]0xF6)e"
$secret = ConvertTo-SecureString ("aA1!" + [guid]::NewGuid()) -AsPlainText -Force
New-LocalUser $name -Password $secret -PasswordNeverExpires | Out-Null
Add-LocalGroupMember -SID S-1-5-32-545 -Member $name                          # "Users", whatever it is called here
$place = "C:\Users\Public\check"                                              # what the account can read
New-Item -ItemType Directory -Force $place | Out-Null
Copy-Item (Get-ChildItem -Exclude .git) $place -Recurse -Force

$start = [Diagnostics.ProcessStartInfo]::new((Get-Command $Program).Source)   # Start-Process would hand on this account's folders and settings
foreach ($word in $Rest) { $start.ArgumentList.Add($word) }
$start.UserName, $start.Password, $start.LoadUserProfile, $start.WorkingDirectory = $name, $secret, $true, $place
$start.RedirectStandardOutput = $start.RedirectStandardError = $true
$start.StandardOutputEncoding = $start.StandardErrorEncoding = [Text.Encoding]::UTF8
$run = [Diagnostics.Process]::Start($start)
$problems = $run.StandardError.ReadToEndAsync()
while ($null -ne ($line = $run.StandardOutput.ReadLine())) { $line }
$run.WaitForExit()
$problems.Result
"$name ended with $($run.ExitCode)"
exit $run.ExitCode
