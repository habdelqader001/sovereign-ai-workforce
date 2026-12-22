"""What the system assistant may run by itself, what waits for the operator, and what it never runs.

classify() sorts one shell command line into
  READ     read-only checks from a known list: they run at once, as the app's account, without a shell
           unless the line is a pipeline of such checks;
  CHANGE   everything else: it runs only after the operator has seen the exact line and confirmed it;
  BLOCKED  never run: it would show a secret, needs a terminal, erases a disk, runs a download unseen,
           takes the assistant's own model or API down, or changes the assistant's own rules or log.
A CHANGE carries what the operator is warned about before deciding: it reaches the internet, it
cannot be undone, it needs administrator rights.

The list is conservative on purpose. Anything not recognised as a read-only check is a CHANGE, so a
mistake here costs the operator one more confirmation, never a command run behind their back.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

READ, CHANGE, BLOCKED = "read", "change", "blocked"
MAX_LENGTH = 4000

# ---------------------------------------------------------------------------- secrets
# Files that hold passwords, keys or tokens. Never read through the assistant: their content would go to the
# model and into the log. The operator can open them on the Spark if they need to.
SECRET_PATHS = re.compile(
    r"(^|/)\.env(\.[^/]*)?$|(^|/)\.env/|"
    r"^/etc/g?shadow|^/etc/sudoers|^/etc/ssh/ssh_host_[^/]*key$|"
    r"(^|/)\.ssh/(id_[^/.]+|[^/]*_key|[^/]*\.pem)$|"
    r"\.(pem|key|p12|pfx|jks|keystore|kdbx)$|"
    r"(^|/)\.netrc$|\.git-credentials$|(^|/)\.docker/config\.json$|(^|/)\.config/gh/|"
    r"(^|/)\.huggingface/|huggingface/(stored_)?tokens?$|(^|/)\.cache/huggingface/token|"
    r"^/proc/[^/]+/environ$|(^|/)\.aws/|(^|/)\.kube/|(^|/)\.gnupg/|(^|/)\.password-store/|"
    r"(^|/)\.local/share/keyrings/|^/var/lib/tailscale|/NetworkManager/system-connections|wpa_supplicant[^/]*\.conf$|"
    r"(^|/)sovereign-ai-gateway(/|$)|(^|/)\.ngc/|(^|/)credentials(\.json)?$|(^|/)secrets?(\.ya?ml|\.json)?$",
    re.I)
# The assistant's own rules and log: changed by a person, not by the assistant.
OWN_FILES = re.compile(r"(^|/)config/policy\.yaml$|(^|/)sysadmin/actions\.jsonl$|(^|/)var/sysadmin(/|$)", re.I)

# ---------------------------------------------------------------------------- read-only checks
SIMPLE_READ = {
    "uptime", "uname", "whoami", "id", "groups", "nproc", "arch", "lscpu", "lsblk", "lsusb", "lspci", "lsmod",
    "free", "df", "du", "vmstat", "iostat", "mpstat", "pidstat", "sensors", "who", "w", "last", "lastlog", "users",
    "ps", "pgrep", "pstree", "ss", "netstat", "lsof", "findmnt", "ls", "stat", "file", "readlink", "realpath",
    "basename", "dirname", "which", "whereis", "wc", "head", "tail", "cat", "grep", "egrep", "fgrep", "zgrep",
    "sort", "uniq", "cut", "tr", "column", "nl", "md5sum", "sha256sum", "sha1sum", "cksum", "tree", "echo",
    "printf", "true", "test", "[", "cd", "pwd", "sleep", "getconf", "locale", "getent", "dpkg-query", "numactl", "lstopo", "nvcc", "tegrastats", "jq", "diff", "cmp", "seq",
}
# Commands that read, but have options that write, follow forever or change something.
FORBIDDEN_FLAGS = {
    "tail": {"-f", "-F", "--follow", "--retry"},
    "find": {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"},
    "journalctl": {"-f", "--follow", "--rotate", "--flush", "--sync", "--relinquish-var", "--smart-relinquish-var",
                   "--setup-keys", "--update-catalog", "--vacuum-size", "--vacuum-time", "--vacuum-files"},
    "dmesg": {"-c", "-C", "-D", "-E", "-n", "--clear", "--read-clear", "--console-off", "--console-on",
              "--console-level", "-w", "--follow", "-W", "--follow-new"},
    "sort": {"-o", "--output"},
    "date": {"-s", "--set"},
    "hostname": {"-b", "--boot", "-F", "--file"},
    "lsof": {"-r", "+r"},
    "tree": {"-o"},
}
SUBCOMMAND_READ = {
    "systemctl": {"status", "show", "list-units", "list-unit-files", "list-timers", "list-sockets", "list-dependencies",
                  "list-jobs", "is-active", "is-enabled", "is-failed", "is-system-running", "cat", "get-default", "--failed"},
    "docker": {"ps", "images", "inspect", "logs", "info", "version", "stats", "top", "port", "diff", "history",
               "system", "network", "volume", "image", "container", "compose", "buildx"},
    "tailscale": {"status", "version", "ip", "whois"},
    "snap": {"list", "info", "services", "version", "changes", "connections"},
    "apt": {"list", "show", "policy", "depends", "rdepends", "search"},
    "apt-cache": {"policy", "show", "search", "depends", "rdepends", "madison", "showpkg", "stats"},
    "pip": {"list", "show", "freeze", "check", "--version"},
    "pip3": {"list", "show", "freeze", "check", "--version"},
    "timedatectl": {"status", "show", "list-timezones"},
    "hostnamectl": {"status"},
    "localectl": {"status"},
    "loginctl": {"list-sessions", "list-users", "list-seats", "show-session", "session-status", "show-user", "user-status"},
    "ip": {"addr", "address", "a", "link", "l", "route", "r", "neigh", "n", "rule", "-br", "-brief", "-s", "-4", "-6",
           "-c", "-color", "-details", "-d", "-o", "-oneline", "-j", "-json", "-p", "-pretty", "maddr", "netns", "tunnel"},
    "nmcli": {"general", "g", "networking", "n", "radio", "r", "connection", "con", "c", "device", "dev", "d",
              "-t", "-f", "--fields", "-p", "--pretty", "-g", "--get-values", "-c", "--colors"},
}
# Second words that turn an otherwise read-only command into a change.
SUBCOMMAND_WRITE = {
    "docker": {"rm", "rmi", "prune", "kill", "stop", "start", "restart", "pause", "unpause", "run", "exec", "create",
               "pull", "push", "build", "tag", "update", "rename", "cp", "commit", "load", "save", "import", "export",
               "login", "logout", "up", "down", "attach", "wait", "events", "connect", "disconnect", "-f", "--follow"},
    "ip": {"add", "del", "delete", "change", "replace", "set", "flush", "append", "save", "restore", "exec"},
    "nmcli": {"up", "down", "add", "modify", "mod", "delete", "del", "reload", "load", "import", "export", "connect",
              "disconnect", "set", "on", "off", "reapply", "monitor", "rescan", "hotspot", "hostname", "clone", "edit"},
    "snap": set(), "apt": set(), "apt-cache": set(), "systemctl": set(), "tailscale": set(),
}
NVIDIA_SMI_WRITE = re.compile(
    r"^(-r|--gpu-reset|-pm|--persistence-mode|-pl|--power-limit|-c|--compute-mode|-e|--ecc-config|-p|"
    r"--reset-ecc-errors|-ac|--applications-clocks|-rac|--reset-applications-clocks|-lgc|--lock-gpu-clocks|"
    r"-rgc|--reset-gpu-clocks|-lmc|--lock-memory-clocks|-rmc|--reset-memory-clocks|-am|--accounting-mode|"
    r"-caa|--clear-accounted-apps|--auto-boost[^ ]*|-mig|--multi-instance-gpu|-cc|--cuda-clocks|-dm|--driver-model|"
    r"-fdm|--force-driver-model|-f|--filename|mig|drain|conf-compute|clocks|-gtt|--gpu-target-temp|-gom|--gom)(=.*)?$")
DPKG_READ = {"-l", "--list", "-s", "--status", "-L", "--listfiles", "-S", "--search", "-p", "--print-avail",
             "--print-architecture", "--print-foreign-architectures", "--get-selections", "-C", "--audit", "--version"}

# ---------------------------------------------------------------------------- never
INTERACTIVE = {"vi", "vim", "nvim", "nano", "emacs", "pico", "ed", "less", "more", "most", "man", "htop", "btop",
               "atop", "iotop", "nmtui", "watch", "mc", "tmux", "screen", "visudo", "vipw", "su", "passwd",
               "mysql", "psql", "ftp", "telnet", "irb", "node", "ipython", "jupyter", "gdb", "nethogs", "iftop"}
SHELLS = {"bash", "sh", "zsh", "dash", "fish", "ksh"}
ERASE_DISK = {"mkfs", "wipefs", "fdisk", "sfdisk", "cfdisk", "parted", "gdisk", "sgdisk", "blkdiscard", "mkswap"}
SYSTEM_ROOTS = {"/", "/*", "/home", "/home/*", "/etc", "/usr", "/var", "/boot", "/bin", "/sbin", "/lib", "/lib64",
                "/opt", "/root", "/srv", "/snap", "~", "~/", "~/*", "$HOME", "$HOME/", "$HOME/*", "${HOME}", "."}
# What the assistant itself stands on: the dashboard's API and the inference container it talks to.
OWN_PROCESSES = re.compile(r"ai-workforce|serve-api|uvicorn|asaw-vllm|vllm", re.I)

# ---------------------------------------------------------------------------- warnings for a change
NETWORK = {
    "curl", "wget", "ping", "ping6", "traceroute", "tracepath", "mtr", "dig", "nslookup", "host", "nc", "ncat",
    "netcat", "ssh", "scp", "sftp", "rsync", "ngc", "hf", "huggingface-cli", "npm", "npx", "yarn", "pnpm",
    "conda", "mamba", "add-apt-repository", "cloudflared", "speedtest", "speedtest-cli", "iperf3", "aria2c",
}
NETWORK_SUB = {
    "apt": {"update", "upgrade", "install", "full-upgrade", "dist-upgrade", "download", "source", "reinstall"},
    "apt-get": {"update", "upgrade", "install", "full-upgrade", "dist-upgrade", "download", "source", "build-dep"},
    "snap": {"install", "refresh", "download"},
    "pip": {"install", "download", "wheel"}, "pip3": {"install", "download", "wheel"}, "uv": {"pip", "add", "sync", "tool"},
    "git": {"clone", "fetch", "pull", "push", "ls-remote", "submodule"},
    "docker": {"pull", "push", "login", "run", "build", "compose"},
    "tailscale": {"up", "login", "netcheck", "ping", "funnel", "serve"},
    "gpg": {"--recv-keys", "--receive-keys", "--refresh-keys"},
    "apt-key": {"adv"},
}
DESTRUCTIVE = {"rm", "rmdir", "shred", "unlink", "truncate", "dd", "kill", "pkill", "killall", "reboot", "shutdown",
               "poweroff", "halt", "userdel", "deluser", "groupdel", "delgroup", "swapoff", "umount", "iptables",
               "nft", "ufw"}
DESTRUCTIVE_SUB = {
    "apt": {"remove", "purge", "autoremove"}, "apt-get": {"remove", "purge", "autoremove", "clean"},
    "dpkg": {"-r", "--remove", "-P", "--purge"}, "snap": {"remove", "revert", "disable"},
    "pip": {"uninstall"}, "pip3": {"uninstall"},
    "docker": {"rm", "rmi", "prune", "kill", "stop", "down"},
    "systemctl": {"stop", "disable", "mask", "kill", "isolate", "reboot", "poweroff", "halt", "kexec", "rescue", "emergency"},
    "git": {"reset", "clean", "checkout", "restore", "push"},
    "crontab": {"-r"}, "journalctl": {"--vacuum-size", "--vacuum-time", "--vacuum-files"},
    "tailscale": {"down", "logout"}, "nmcli": {"down", "delete", "del", "off"}, "ip": {"del", "delete", "flush"},
    "sed": {"-i", "--in-place"}, "find": {"-delete"}, "chmod": {"-R", "--recursive"}, "chown": {"-R", "--recursive"},
}
ROOT_USUALLY = {"apt", "apt-get", "dpkg", "snap", "systemctl", "reboot", "shutdown", "poweroff", "halt", "mount",
                "umount", "useradd", "usermod", "userdel", "ufw", "iptables", "nft", "modprobe", "sysctl"}

# ---------------------------------------------------------------------------- routine changes
# What "Allow all for this session" covers. Not "everything that is not dangerous": that list would never be complete,
# and what the model reads on the way (logs, file names, web pages) can carry text that tries to steer it. Instead
# these programs, with these first words and these options. One unknown word or option, and the operator is asked.
_YES = r"-y|-yy|--yes|--assume-yes|-q|-qq|--quiet"
ROUTINE: dict[str, tuple[set[str], str]] = {
    "apt": ({"install", "update", "upgrade", "reinstall"}, _YES + r"|--no-install-recommends|--fix-broken|-f|--only-upgrade"),
    "apt-get": ({"install", "update", "upgrade", "reinstall"}, _YES + r"|--no-install-recommends|--fix-broken|-f|--only-upgrade"),
    "snap": ({"install", "refresh"}, r"--stable|--channel=[\w./-]+"),
    "pip": ({"install", "download"}, r"-q|--quiet|-U|--upgrade|--user|--no-cache-dir|--no-input"),
    "pip3": ({"install", "download"}, r"-q|--quiet|-U|--upgrade|--user|--no-cache-dir|--no-input"),
    "git": ({"clone", "fetch", "pull"}, r"-q|--quiet|--depth=?\d*|--single-branch|--ff-only|--progress|--all|--tags"),
    "docker": ({"pull", "start"}, r"-q|--quiet|--platform=[\w/]+"),
    "systemctl": ({"start", "restart", "reload", "try-restart", "enable", "daemon-reload", "reset-failed"}, r"--user|--now|--no-pager|--quiet|-q"),
    "hf": ({"download"}, r"--quiet"), "huggingface-cli": ({"download"}, r"--quiet"),
}
ROUTINE_ALONE = {"mkdir": r"-p|--parents|-v", "touch": r"-c", "sync": r"", "ldconfig": r""}
# curl only shows what it fetches; wget saves it, and never over a file that is there
_CURL = r"-[fsSLI#]+|--fail|--silent|--show-error|--location|--head|--progress-bar"
_WGET = r"-q|--quiet|--no-verbose|-nv|--progress=\w+"
# Restarting these can cut the operator off, or take the app down.
TOUCHY_UNITS = re.compile(r"ssh|network|tailscale|wpa|systemd|resolved|firewall|ufw|gdm|display|docker|containerd|dbus|polkit|asaw|vllm|sudo", re.I)
QUIET_VARIABLES = re.compile(r"^(DEBIAN_FRONTEND|NEEDRESTART_MODE|NEEDRESTART_SUSPEND|LANG|LC_ALL)=[\w.-]*$")
SENDS = {"scp", "sftp", "rsync", "nc", "ncat", "netcat", "ssh", "ftp", "cloudflared", "ngrok"}
SENDS_SUB = {"git": {"push"}, "docker": {"push", "login"}, "hf": {"upload"}, "huggingface-cli": {"upload"}, "tailscale": {"funnel", "serve"}}
CURL_SENDS = re.compile(r"^(-[A-Za-z]*[dFTX]\S*|--data.*|--form.*|--upload-file.*|--request.*|--json.*|--post-.*|--body-.*|--method.*)$")

OPERATORS = {"|", "||", "&&", ";", "&", ";;", "|&"}
REDIRECTS = {">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|", "<>"}


@dataclass
class Verdict:
    kind: str                                   # READ, CHANGE or BLOCKED
    reason: str = ""                            # why it is blocked, or why it is a change
    network: bool = False                       # reaches outside the Spark: a download, an install, another host
    destructive: bool = False                   # removes, overwrites or stops something; cannot simply be undone
    root: bool = False                          # runs something with sudo
    sends: bool = False                         # can send data from the Spark to another computer
    routine: bool = False                       # covered by "Allow all for this session"
    warnings: list[str] = field(default_factory=list)      # in plain words, for the confirmation
    simple: list[str] | None = None             # a single read-only command, run without a shell

    def public(self) -> dict:
        return {"kind": self.kind, "reason": self.reason, "network": self.network, "destructive": self.destructive,
                "root": self.root, "sends": self.sends, "routine": self.routine, "warnings": list(self.warnings)}


def _tokens(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _segments(tokens: list[str]) -> tuple[list[list[str]], list[str], list[tuple[str, str]]]:
    """Split into simple commands. Returns (commands, operators between them, redirections (op, target))."""
    commands: list[list[str]] = [[]]
    ops: list[str] = []
    redirs: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in OPERATORS:
            ops.append(tok)
            commands.append([])
        elif tok in REDIRECTS:
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if commands[-1] and re.fullmatch(r"\d", commands[-1][-1]):          # 2> file: the "2" belongs to the redirection
                commands[-1].pop()
            redirs.append((tok, target))
            i += 1
        else:
            commands[-1].append(tok)
        i += 1
    return [c for c in commands if c], ops, redirs


def _program(words: list[str]) -> tuple[list[str], bool, bool]:
    """The command without a leading sudo, env, wrappers or variable assignments: (words, uses sudo, sets variables)."""
    root = assigns = False
    while words:
        head = words[0]
        if head == "sudo":
            root = True
            words = words[1:]
            while words and words[0].startswith("-"):                   # sudo's own options: -E, -H, -u user ...
                flag = words[0]
                words = words[1:]
                if flag in ("-u", "-g", "-U", "-C", "-h", "-p", "-r", "-t", "-D", "-R", "-T") and words:
                    words = words[1:]
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", head):
            assigns = True
            words = words[1:]
            continue
        rest = [w for w in words[1:] if not w.startswith("-") and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w)]
        if head == "env" and rest:                                       # env VAR=x command: the command counts
            assigns = assigns or any("=" in w for w in words[1:])
            words = words[words.index(rest[0]):]
            continue
        if head in ("command", "nice", "ionice", "time", "nohup", "stdbuf", "timeout") and len(words) > 1:
            words = words[1:]
            while words and (words[0].startswith("-") or re.fullmatch(r"\d+(\.\d+)?[smhd]?", words[0])):
                words = words[1:]
            continue
        break
    return words, root, assigns


def _name(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _first_positional(args: list[str]) -> str:
    for a in args:
        if not a.startswith("-"):
            return a
    return args[0] if args else ""


def _is_read(name: str, args: list[str]) -> bool:
    """A read-only check from the known list, with options that keep it one."""
    if any(a.split("=", 1)[0] in FORBIDDEN_FLAGS.get(name, ()) for a in args):
        return False
    if name in SIMPLE_READ or name in ("find", "journalctl", "dmesg"):
        return True
    if name == "hostname":
        return all(a.startswith("-") for a in args)
    if name == "date":
        return all(a.startswith(("+", "-")) for a in args)
    if name == "top":
        return any(a.startswith("-b") for a in args)
    if name == "nvidia-smi":
        return not any(NVIDIA_SMI_WRITE.match(a) for a in args)
    if name == "dpkg":
        return bool(args) and args[0].split("=", 1)[0] in DPKG_READ
    if name in ("mount", "swapon"):
        return not args or args in (["--show"], ["-l"], ["-s"], ["--summary"])
    if name == "crontab":
        return args == ["-l"]
    if name in ("python3", "python"):
        return args in (["--version"], ["-V"])
    if name in SUBCOMMAND_READ:
        if any(a in SUBCOMMAND_WRITE.get(name, ()) for a in args):
            return False
        if name in ("ip", "nmcli"):
            return not args or args[0] in SUBCOMMAND_READ[name]
        if name == "systemctl" and not args:
            return True
        if name == "docker" and "stats" in args and "--no-stream" not in args:
            return False
        return _first_positional(args) in SUBCOMMAND_READ[name]
    return False


def _is_routine(words: list[str]) -> bool:
    """One simple command that a session permission covers: a read-only check (with sudo, say) or a routine change."""
    prog, _, _ = _program(words)
    if not prog or "/" in prog[0]:                                        # a program by its path could be any file
        return False
    before = words[: len(words) - len(prog)]
    if any("=" in w and not QUIET_VARIABLES.match(w) for w in before) or any(w.startswith("-") and w not in ("-E", "-H", "-n") for w in before):
        return False                                                      # variables and sudo options can change what runs
    name, args = prog[0], prog[1:]
    if _is_read(name, args):
        return True
    flags, rest = [a for a in args if a.startswith("-")], [a for a in args if not a.startswith("-")]
    if name in ("curl", "wget"):
        return bool(rest) and all(re.fullmatch(_CURL if name == "curl" else _WGET, f) for f in flags) \
            and all(re.fullmatch(r"https://[\w.-]+(:\d+)?/[^?#@\s]{0,300}", u) and not re.search(r"/\.[^/]*$|\.\.", u) for u in rest)       # no query: nothing is sent along
    if name in ROUTINE_ALONE:
        return all(re.fullmatch(ROUTINE_ALONE[name], f) for f in flags) and not any(re.search(r"(^|/)\.|^/(etc|usr|boot|lib|bin|sbin|dev|proc|sys)(/|$)|\.\.", p) for p in rest)
    if name not in ROUTINE or not rest:
        return False
    subs, allowed = ROUTINE[name]
    if rest[0] not in subs or not all(re.fullmatch(allowed, f) for f in flags):
        return False
    things = rest[1:]
    if name == "systemctl":
        return not any("/" in u or TOUCHY_UNITS.search(u) for u in things) and (bool(things) or rest[0] in ("daemon-reload", "reset-failed"))
    if name == "git":
        return all(re.fullmatch(r"https://[\w.-]+/[\w./~-]+|[\w][\w./-]*", x) and ".." not in x for x in things)
    if name == "docker":
        return bool(things) and not any(OWN_PROCESSES.search(x) for x in things) if rest[0] == "start" else bool(things)
    # packages by name (and version) from the places already set up: no path, no address, no "name-" (which removes)
    slash = "/" if name in ("hf", "huggingface-cli") else ""
    return all(re.fullmatch(r"[A-Za-z0-9][\w.+:~=<>!,\[\]%s-]*" % slash, x) and "//" not in x and ".." not in x and not x.endswith(("-", ".deb", ".whl", ".tar.gz", ".zip")) for x in things)


def _sends(name: str, args: list[str]) -> bool:
    if name in ("curl", "wget"):
        return any(CURL_SENDS.match(a) for a in args)
    return name in SENDS or any(a in SENDS_SUB.get(name, ()) for a in args[:2])


def _paths(words: list[str]) -> list[str]:
    out = []
    for w in words:
        value = w.split("=", 1)[1] if w.startswith("-") and "=" in w else w
        if value and not value.startswith("-"):
            out.append(value)
    return out


def _quiet_redirect(op: str, target: str) -> bool:
    """A redirection a read-only check may have: errors thrown away, streams joined, a file read in."""
    return (op in (">", ">>", "&>", ">|") and target == "/dev/null") or (op == ">&" and target in ("1", "2")) or op == "<"


def _blocked(words: list[str], redirs: list[tuple[str, str]], home: str) -> str:
    """Why this simple command is never run, or ""."""
    if words[:1] == ["sudo"] and any(a in ("-i", "-s", "--login", "--shell") for a in words[1:4]):
        return "an administrator shell needs a terminal; run each command with sudo instead"
    for p in _paths(words[1:] + [t for _, t in redirs]):
        expanded = home + p[1:] if p.startswith("~") else p
        if SECRET_PATHS.search(p) or SECRET_PATHS.search(expanded):
            return "it would show or change a file with passwords, keys or tokens (%s); open it on the Spark yourself if you need to" % p
        if OWN_FILES.search(p) or OWN_FILES.search(expanded):
            return "it touches the assistant's own rules or its log, which only a person changes"
    prog, _, _ = _program(words)
    if not prog:
        return ""
    name, args = _name(prog[0]), prog[1:]
    if name in ("env", "printenv", "compgen") or (name in ("export", "declare", "set") and (not args or args[0] in ("-p", "-x"))):
        return "it would print the environment, which holds the app's keys"
    if name in INTERACTIVE or (name == "top" and not _is_read("top", args)):
        return "%s needs a terminal to type in; use a command that prints and ends (for example top -b -n 1)" % name
    if name in SHELLS and "-c" not in args:
        return "an interactive shell needs a terminal"
    if name in ("python", "python3") and not args:
        return "an interactive Python needs a terminal"
    if name in ERASE_DISK or name.startswith("mkfs"):
        return "it erases or repartitions a disk"
    if name == "dd" and any(a.startswith("of=/dev/") for a in args):
        return "it writes straight onto a disk"
    targets = [a for a in args if not a.startswith("-")]
    if name in ("rm", "chmod", "chown", "chgrp") and any(t.rstrip() in SYSTEM_ROOTS for t in targets) \
            and (name != "rm" or any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*|--recursive", a) for a in args)):
        return "it would delete or change a whole system folder or the home folder"
    if name in ("kill", "pkill", "killall") and OWN_PROCESSES.search(" ".join(args)):
        return "it would stop the dashboard's API or the model this assistant runs on; use Unload on Spark health"
    if name == "docker" and OWN_PROCESSES.search(" ".join(args)) and any(a in ("stop", "kill", "rm", "restart", "pause") for a in args):
        return "it would stop the model this assistant runs on; use Unload on Spark health"
    if name == "systemctl" and any(a in ("stop", "restart", "kill", "disable", "mask") for a in args) \
            and any(re.fullmatch(r"docker(\.service|\.socket)?|containerd(\.service)?", a) for a in args):
        return "stopping Docker stops the model this assistant runs on; do it from a terminal on the Spark"
    if prog[0].endswith("scripts/stop.sh"):
        return "it would stop the dashboard's API, and with it this conversation"
    if name == "history" and "-c" in args:
        return "it would clear the shell history"
    return ""


def classify(line: str, home: str = "~") -> Verdict:
    """Sort one command line. `home` is the account's home folder, for paths written with ~."""
    text = (line or "").strip()
    if not text:
        return Verdict(BLOCKED, "the command is empty")
    if len(text) > MAX_LENGTH or "\x00" in text:
        return Verdict(BLOCKED, "the command is too long to show and check")
    if "\n" in text or "\r" in text:
        return Verdict(BLOCKED, "it is several lines; propose one command line at a time")
    if re.search(r":\s*\(\s*\)\s*\{", text):
        return Verdict(BLOCKED, "it is a fork bomb")
    try:
        tokens = _tokens(text)
    except ValueError:
        return Verdict(CHANGE, "its quotes do not close, so it could not be checked word by word",
                       warnings=["It could not be checked word by word."])
    commands, ops, redirs = _segments(tokens)
    if not commands:
        return Verdict(BLOCKED, "there is no command in it")
    substitution = any(mark in text for mark in ("$(", "`", "<(", ">("))

    if re.search(r"\b(curl|wget|fetch)\b[^|]*\|\s*(sudo\s+(-\S+\s+)*)?((ba|z|da|k)?sh|python3?)\b", " ".join(tokens)):
        return Verdict(BLOCKED, "it runs a script from the internet without anyone seeing it first; download it, "
                                "look at it, then run it as separate steps")
    for words in commands:
        why = _blocked(words, redirs, home)
        if why:
            return Verdict(BLOCKED, why)
    for op, target in redirs:
        if op in (">", ">>", ">|", "&>", "&>>") and re.match(r"/dev/(sd|nvme|vd|hd|mmcblk|disk)", target):
            return Verdict(BLOCKED, "it writes straight onto a disk")

    programs = [_program(w) for w in commands]
    if not substitution and all(op in ("|", "&&", "||", ";") for op in ops) and all(_quiet_redirect(o, t) for o, t in redirs) \
            and all(prog and not root and not assigns and _is_read(_name(prog[0]), prog[1:]) for prog, root, assigns in programs):
        bare = len(commands) == 1 and not ops and not redirs and not any(re.search(r"[*?\[~$]", w) for w in commands[0])
        return Verdict(READ, simple=commands[0] if bare else None)

    verdict = Verdict(CHANGE)
    reasons = []
    names = []
    for prog, root, _ in programs:
        if not prog:
            continue
        name, args = _name(prog[0]), prog[1:]
        names.append(name)
        sub = _first_positional(args)
        verdict.root = verdict.root or root
        if name in NETWORK or sub in NETWORK_SUB.get(name, ()) or any(a in NETWORK_SUB.get(name, ()) for a in args[:2]):
            verdict.network = verdict.network or not (name in ("pip", "pip3") and "--no-index" in args)
        if name in ("ssh", "scp", "rsync") and any("@" in a or ":" in a for a in args):
            verdict.network = True
        verdict.sends = verdict.sends or _sends(name, args)
        if name in DESTRUCTIVE or sub in DESTRUCTIVE_SUB.get(name, ()) or any(a in DESTRUCTIVE_SUB.get(name, ()) for a in args):
            verdict.destructive = True
        if name in ROOT_USUALLY and not root and not _is_read(name, args):
            reasons.append("%s usually needs sudo" % name)
        elif not _is_read(name, args):
            reasons.append(name)
    if any(op in (">", ">|", "&>") and target != "/dev/null" for op, target in redirs):
        verdict.destructive = True
        reasons.append("it writes over a file")
    if substitution:
        reasons.append("it uses shell substitution")
    verdict.reason = ("not a read-only check: " + ", ".join(dict.fromkeys(reasons)) if reasons
                      else "it needs administrator rights" if verdict.root else "it changes the system")
    if any(n in ("reboot", "shutdown", "poweroff", "halt") for n in names) or \
            any(n == "systemctl" and a in ("reboot", "poweroff", "halt") for n, w in zip(names, commands) for a in w):
        verdict.warnings.append("The Spark stops or restarts: the model and this conversation end.")
    if verdict.destructive:
        verdict.warnings.append("This removes, overwrites or stops something. It can't simply be undone.")
    if verdict.network:
        verdict.warnings.append("This reaches the internet: it may download software or data to the Spark.")
    if verdict.sends:
        verdict.warnings.append("This can send data from the Spark to another computer.")
    if verdict.root:
        verdict.warnings.append("This runs with administrator rights (sudo).")
    verdict.routine = not (verdict.destructive or verdict.sends or substitution) and all(op in ("&&", "||", ";", "|") for op in ops) \
        and all(_quiet_redirect(o, t) for o, t in redirs) and all(_is_routine(w) for w in commands)
    return verdict


# Programs that run what they are given: what comes out cannot be told from the line.
RUNS_ANYTHING = re.compile(r"(?:^|[\s;&|(])(?:\S*/)?(?:bash|sh|zsh|dash|ksh|fish|python[\d.]*|perl|ruby|node|eval|exec|source|xargs|parallel|at|batch|crontab|systemd-run|nohup|setsid|screen|tmux|docker\s+(?:exec|run))(?:\s|$)|-exec\b|-delete\b", re.I)


def serious(line: str, verdict: Verdict) -> bool:
    """Asked about even when the operator gave full control: it removes, overwrites, stops or sends something, touches what the
    assistant runs on, or hides what it does."""
    return verdict.kind == CHANGE and (verdict.destructive or verdict.sends or bool(OWN_PROCESSES.search(line)) or bool(RUNS_ANYTHING.search(line))
                                       or any(mark in line for mark in ("$(", "`", "<(", ">(")))
