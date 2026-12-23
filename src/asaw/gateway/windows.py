"""What the gateway asks Windows for. Everything else in this package is the same on a Mac and on Windows.

  credentials     the API keys at rest, in Windows Credential Manager (the keychain of Windows)
  private_folder  a folder only this account, the system and administrators can open (mode 700)
  Answers         hands a password to ssh's helper through a pipe only this account can open
  networks        the local networks this computer is attached to
  ends_in         whether a connection inside this computer ends in a certain program
  scripted_proxy  the proxy server for an address, where a script says which
  publisher       who signed a program, when Windows trusts the signature
  tie             ends a child process with this one, however this one ends

It calls the system's own functions through ctypes, so nothing has to be installed. The module can be
imported anywhere; its functions work on Windows only.
"""
from __future__ import annotations

import ctypes
import os
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from ctypes import POINTER, Structure, byref, c_byte, c_char_p, c_int, c_ubyte, c_ulonglong, c_void_p, c_wchar, c_wchar_p, sizeof
from ctypes import wintypes as w
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

NT = os.name == "nt"
NO_WINDOW, NEW_GROUP = 0x08000000, 0x00000200
# For every program the gateway starts: without this, ssh or curl would open a black console window each time.
QUIET: Dict[str, Any] = {"creationflags": NO_WINDOW} if NT else {}
# For what must go on when this process ends (on a Mac: a session of its own).
APART: Dict[str, Any] = {"creationflags": NO_WINDOW | NEW_GROUP} if NT else {"start_new_session": True}

_libraries: Dict[str, Any] = {}


def _dll(name: str) -> Any:
    if name not in _libraries:
        _libraries[name] = ctypes.WinDLL(name, use_last_error=True)          # type: ignore[attr-defined]
    return _libraries[name]


def _call(library: str, name: str, result: Any, *kinds: Any) -> Any:
    """One function of Windows, with its types: without them a 64-bit handle would be cut to 32 bits."""
    function = getattr(_dll(library), name)
    function.restype, function.argtypes = result, list(kinds)
    return function


def _fail(what: str, code: Optional[int] = None) -> OSError:
    code = ctypes.get_last_error() if code is None else code                 # type: ignore[attr-defined]
    return OSError(code, "%s (Windows error %d: %s)" % (what, code, ctypes.FormatError(code).strip()))      # type: ignore[attr-defined]


# ---------------------------------------------------------------------------- Windows Credential Manager
class _FileTime(Structure):
    _fields_ = [("low", w.DWORD), ("high", w.DWORD)]


class _Credential(Structure):
    _fields_ = [("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", c_wchar_p), ("Comment", c_wchar_p), ("LastWritten", _FileTime),
                ("CredentialBlobSize", w.DWORD), ("CredentialBlob", POINTER(c_ubyte)), ("Persist", w.DWORD), ("AttributeCount", w.DWORD),
                ("Attributes", c_void_p), ("TargetAlias", c_wchar_p), ("UserName", c_wchar_p)]


_GENERIC, _THIS_COMPUTER, _NOT_FOUND = 1, 2, 1168        # kept for this account on this computer, never roaming to another one


def credential_put(target: str, account: str, value: str) -> None:
    data = value.encode("utf-8")
    blob = (c_ubyte * len(data)).from_buffer_copy(data)
    item = _Credential(Type=_GENERIC, TargetName=target, Comment="Sovereign AI Workforce", CredentialBlobSize=len(data),
                       CredentialBlob=ctypes.cast(blob, POINTER(c_ubyte)), Persist=_THIS_COMPUTER, UserName=account)
    if not _call("advapi32", "CredWriteW", w.BOOL, POINTER(_Credential), w.DWORD)(byref(item), 0):
        raise _fail("Windows Credential Manager did not accept the key")


def credential_get(target: str) -> Optional[str]:
    found = POINTER(_Credential)()
    if not _call("advapi32", "CredReadW", w.BOOL, c_wchar_p, w.DWORD, w.DWORD, POINTER(POINTER(_Credential)))(target, _GENERIC, 0, byref(found)):
        return None
    try:
        return ctypes.string_at(found.contents.CredentialBlob, found.contents.CredentialBlobSize).decode("utf-8", "replace")
    finally:
        _call("advapi32", "CredFree", None, c_void_p)(found)


def credential_delete(target: str) -> None:
    if not _call("advapi32", "CredDeleteW", w.BOOL, c_wchar_p, w.DWORD, w.DWORD)(target, _GENERIC, 0):
        code = ctypes.get_last_error()                                       # type: ignore[attr-defined]
        if code != _NOT_FOUND:
            raise _fail("Windows Credential Manager did not remove the key", code)


# ---------------------------------------------------------------------------- who this is, and what only this account may open
_sid: List[str] = []


def account_sid() -> str:
    """The security id of the account this process runs under (S-1-5-21-...)."""
    if not _sid:
        token, size, text = w.HANDLE(), w.DWORD(), c_wchar_p()
        close = _call("kernel32", "CloseHandle", w.BOOL, w.HANDLE)
        ask = _call("advapi32", "GetTokenInformation", w.BOOL, w.HANDLE, c_int, c_void_p, w.DWORD, POINTER(w.DWORD))
        if not _call("advapi32", "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, POINTER(w.HANDLE))(
                _call("kernel32", "GetCurrentProcess", w.HANDLE)(), 0x0008, byref(token)):
            raise _fail("The account could not be looked up")
        try:
            ask(token, 1, None, 0, byref(size))
            room = ctypes.create_string_buffer(size.value)
            if not ask(token, 1, room, size, byref(size)):
                raise _fail("The account could not be looked up")
            sid = ctypes.cast(room, POINTER(c_void_p)).contents               # TOKEN_USER starts with the pointer to the id
            if not _call("advapi32", "ConvertSidToStringSidW", w.BOOL, c_void_p, POINTER(c_wchar_p))(sid, byref(text)):
                raise _fail("The account could not be looked up")
            _sid.append(str(text.value))
            _call("kernel32", "LocalFree", c_void_p, c_void_p)(text)
        finally:
            close(token)
    return _sid[0]


def _descriptor(rules: str) -> c_void_p:
    made = c_void_p()
    if not _call("advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL, c_wchar_p, w.DWORD, POINTER(c_void_p), c_void_p)(
            rules, 1, byref(made), None):
        raise _fail("The access rules could not be made")
    return made


def _rules_text(descriptor: c_void_p) -> str:
    text = c_wchar_p()
    if not _call("advapi32", "ConvertSecurityDescriptorToStringSecurityDescriptorW", w.BOOL, c_void_p, w.DWORD, w.DWORD, POINTER(c_wchar_p), c_void_p)(
            descriptor, 1, 0x00000004, byref(text), None):
        return ""
    out = str(text.value)
    _call("kernel32", "LocalFree", c_void_p, c_void_p)(text)
    return re.sub(r"^D:P(?:AI|AR)*\(", "D:P(", out)                            # how the rules came there does not matter


def private_folder(path: Path) -> None:
    """Only this account, the system and administrators may open this folder and what is put into it. ssh insists on
    exactly that for its keys and would refuse one in a folder with any other rule. A folder that has the rules is left alone."""
    free = _call("kernel32", "LocalFree", c_void_p, c_void_p)
    made, there, given, rules = _descriptor("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;%s)" % account_sid()), w.BOOL(), w.BOOL(), c_void_p()
    try:
        if access_rules(path) == _rules_text(made):
            return
        _call("advapi32", "GetSecurityDescriptorDacl", w.BOOL, c_void_p, POINTER(w.BOOL), POINTER(c_void_p), POINTER(w.BOOL))(made, byref(there), byref(rules), byref(given))
        code = _call("advapi32", "SetNamedSecurityInfoW", w.DWORD, c_wchar_p, c_int, w.DWORD, c_void_p, c_void_p, c_void_p, c_void_p)(
            str(path), 1, 0x80000004, None, None, rules, None)               # these rules, and none from the folder above
        if code:
            raise _fail("%s could not be made private" % path, code)
    finally:
        free(made)


def access_rules(path: Path) -> str:
    """The folder's or file's access rules as text, in one fixed form ("" when they cannot be read)."""
    made = c_void_p()
    if _call("advapi32", "GetNamedSecurityInfoW", w.DWORD, c_wchar_p, c_int, w.DWORD, c_void_p, c_void_p, c_void_p, c_void_p, POINTER(c_void_p))(
            str(path), 1, 0x00000004, None, None, None, None, byref(made)):
        return ""
    try:
        return _rules_text(made)
    finally:
        _call("kernel32", "LocalFree", c_void_p, c_void_p)(made)


# ---------------------------------------------------------------------------- a password for ssh
class _SecurityAttributes(Structure):
    _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", c_void_p), ("bInheritHandle", w.BOOL)]


class Answers:
    """Answers for ssh's helper (SSH_ASKPASS), one per question, through a named pipe.

    The counterpart of the FIFO that is used on a Mac: the pipe has a random name, only this account can
    open it and nobody from another computer, and each answer can be read once. `asked` counts the questions."""

    def __init__(self, replies: Sequence[str]) -> None:
        self.name, self.asked = "asaw-gateway-" + secrets.token_hex(16), 0
        self._replies, self._over = list(replies), threading.Event()
        rules = _descriptor("D:P(A;;GA;;;%s)" % account_sid())
        attributes = _SecurityAttributes(sizeof(_SecurityAttributes), rules, False)
        make = _call("kernel32", "CreateNamedPipeW", w.HANDLE, c_wchar_p, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, POINTER(_SecurityAttributes))
        self._pipe = make("\\\\.\\pipe\\" + self.name, 0x00080002, 0x00000009, 1, 4096, 0, 0, byref(attributes))       # written only, the first of its name, no waiting, not from the network
        code = ctypes.get_last_error()                                       # type: ignore[attr-defined]
        _call("kernel32", "LocalFree", c_void_p, c_void_p)(rules)
        if self._pipe in (None, w.HANDLE(-1).value):
            raise _fail("The password could not be handed to ssh", code)
        self._thread = threading.Thread(target=self._serve, daemon=True, name="answers")
        self._thread.start()

    def _serve(self) -> None:
        connect = _call("kernel32", "ConnectNamedPipe", w.BOOL, w.HANDLE, c_void_p)
        write = _call("kernel32", "WriteFile", w.BOOL, w.HANDLE, c_char_p, w.DWORD, POINTER(w.DWORD), c_void_p)
        for reply in self._replies:
            while True:
                if self._over.is_set():
                    return
                code = 0 if connect(self._pipe, None) else ctypes.get_last_error()       # type: ignore[attr-defined]
                if code == 535:                                              # the helper is there
                    break
                if code == 232:                                              # it came and went without reading
                    _call("kernel32", "DisconnectNamedPipe", w.BOOL, w.HANDLE)(self._pipe)
                time.sleep(0.03)
            data, done = reply.encode("utf-8") + b"\n", w.DWORD()
            if write(self._pipe, data, len(data), byref(done), None):
                self.asked += 1
                _call("kernel32", "FlushFileBuffers", w.BOOL, w.HANDLE)(self._pipe)       # returns once it was read
            _call("kernel32", "DisconnectNamedPipe", w.BOOL, w.HANDLE)(self._pipe)

    def close(self) -> None:
        self._over.set()
        self._replies = []
        self._thread.join(2)
        _call("kernel32", "CloseHandle", w.BOOL, w.HANDLE)(self._pipe)


def askpass() -> Optional[str]:
    """The program that reads an answer and gives it to ssh: the Windows app itself, started by ssh instead of by a person."""
    program = os.environ.get("ASAW_GATEWAY_ASKPASS") or ""
    return program if program and os.path.isfile(program) else None


# ---------------------------------------------------------------------------- a child that must not outlive this process
class _BasicLimits(Structure):
    _fields_ = [("PerProcessUserTimeLimit", c_ulonglong), ("PerJobUserTimeLimit", c_ulonglong), ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD),
                ("SchedulingClass", w.DWORD)]


class _Limits(Structure):
    _fields_ = [("Basic", _BasicLimits), ("Io", c_ulonglong * 6), ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


_job: List[Any] = []


def tie(process: "subprocess.Popen") -> None:
    """End this child when the gateway ends, also when the gateway is killed. A tunnel left behind would keep its
    connection open and the app's files in use. Does nothing outside Windows and never raises."""
    if not NT:
        return
    try:
        if not _job:
            job, limits = _call("kernel32", "CreateJobObjectW", w.HANDLE, c_void_p, c_wchar_p)(None, None), _Limits()
            limits.Basic.LimitFlags = 0x2000                                 # its processes end when the last handle to it is closed: ours
            if not job or not _call("kernel32", "SetInformationJobObject", w.BOOL, w.HANDLE, c_int, c_void_p, w.DWORD)(job, 9, byref(limits), sizeof(limits)):
                return
            _job.append(job)
        _call("kernel32", "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)(_job[0], int(process._handle))        # type: ignore[attr-defined]
    except (OSError, AttributeError, ValueError):
        pass


# ---------------------------------------------------------------------------- local networks
class _SocketAddress(Structure):
    _fields_ = [("address", c_void_p), ("length", c_int)]


class _Unicast(Structure):
    pass


_Unicast._fields_ = [("Length", w.ULONG), ("Flags", w.DWORD), ("Next", POINTER(_Unicast)), ("Address", _SocketAddress), ("PrefixOrigin", c_int), ("SuffixOrigin", c_int),
                     ("DadState", c_int), ("ValidLifetime", w.ULONG), ("PreferredLifetime", w.ULONG), ("LeaseLifetime", w.ULONG), ("OnLinkPrefixLength", c_ubyte)]


class _Adapter(Structure):
    pass


_Adapter._fields_ = [("Length", w.ULONG), ("IfIndex", w.DWORD), ("Next", POINTER(_Adapter)), ("AdapterName", c_char_p), ("FirstUnicastAddress", POINTER(_Unicast)),
                     ("FirstAnycastAddress", c_void_p), ("FirstMulticastAddress", c_void_p), ("FirstDnsServerAddress", c_void_p), ("DnsSuffix", c_wchar_p),
                     ("Description", c_wchar_p), ("FriendlyName", c_wchar_p), ("PhysicalAddress", c_byte * 8), ("PhysicalAddressLength", w.ULONG), ("Flags", w.ULONG),
                     ("Mtu", w.ULONG), ("IfType", w.ULONG), ("OperStatus", c_int), ("Ipv6IfIndex", w.DWORD), ("ZoneIndices", w.ULONG * 16), ("FirstPrefix", c_void_p),
                     ("TransmitLinkSpeed", c_ulonglong), ("ReceiveLinkSpeed", c_ulonglong), ("FirstWinsServerAddress", c_void_p), ("FirstGatewayAddress", c_void_p)]


class _Interface(Structure):
    """MIB_IF_ROW2 up to the flags that tell a real network card from one that a program made; the rest is room for what follows."""
    _fields_ = [("Luid", c_ulonglong), ("Index", w.ULONG), ("Guid", c_byte * 16), ("Alias", c_wchar * 257), ("Description", c_wchar * 257), ("AddressLength", w.ULONG),
                ("Address", c_ubyte * 32), ("PermanentAddress", c_ubyte * 32), ("Mtu", w.ULONG), ("Type", w.ULONG), ("TunnelType", c_int), ("MediaType", c_int),
                ("PhysicalMediumType", c_int), ("AccessType", c_int), ("DirectionType", c_int), ("Flags", c_ubyte), ("rest", c_ubyte * 512)]


ETHERNET, WIFI = 6, 71
# Tunnels that present themselves as network cards. What is behind them is not the network this computer is in.
_TUNNEL = re.compile(r"\bvpn\b|anyconnect|globalprotect|pangp|fortinet|juniper|pulse secure|check point|sonicwall|zscaler|cloudflare|tailscale|wireguard|wintun|"
                     r"zerotier|openvpn|\btap-|nordlynx|virtualbox|vmware|\bwsl\b|docker|loopback", re.I)


def keep_adapters(found: List[Dict[str, Any]]) -> List[dict]:
    """The adapters that lead to a local network, the ones with a router first. `found`: name, about, type, hardware, router, address, prefix.

    A card that a program made (Hyper-V, WSL, a virtual machine's own network) counts only when there is a router behind it:
    then it is the way this computer reaches its real network."""
    kept = [a for a in found if a["type"] in (ETHERNET, WIFI) and (a["hardware"] or a["router"]) and not _TUNNEL.search(a["name"] + " " + a["about"])]
    kept.sort(key=lambda a: not a["router"])
    return [{"iface": a["name"], "address": a["address"], "prefix": a["prefix"]} for a in kept]


def adapters() -> List[Dict[str, Any]]:
    """Every adapter that is up and has an IPv4 address, as Windows describes it."""
    ask = _call("iphlpapi", "GetAdaptersAddresses", w.ULONG, w.ULONG, w.ULONG, c_void_p, c_void_p, POINTER(w.ULONG))
    size = w.ULONG(16384)
    for _ in range(4):
        room = ctypes.create_string_buffer(size.value)
        code = ask(2, 0x8E, None, room, byref(size))                         # IPv4; with routers, without what is not needed
        if code != 111:
            break
    if code:
        return []
    out: List[Dict[str, Any]] = []
    at = ctypes.cast(room, POINTER(_Adapter))
    while at:
        item = at.contents
        row = _Interface(Index=item.IfIndex)
        known = _call("iphlpapi", "GetIfEntry2", w.ULONG, POINTER(_Interface))(byref(row)) == 0
        address = item.FirstUnicastAddress
        while address and item.OperStatus == 1:
            raw = ctypes.string_at(address.contents.Address.address, 8)      # sockaddr_in: family, port, the four numbers
            out.append({"name": item.FriendlyName or "", "about": item.Description or "", "type": int(item.IfType), "hardware": bool(row.Flags & 1) if known else True,
                        "router": bool(item.FirstGatewayAddress), "address": ".".join(str(n) for n in raw[4:8]), "prefix": int(address.contents.OnLinkPrefixLength)})
            address = address.contents.Next
        at = item.Next
    return out


def networks() -> List[dict]:
    """[{"iface", "address", "prefix"}] of the local networks this computer is attached to, most likely the Wi-Fi first."""
    return keep_adapters(adapters())


# ---------------------------------------------------------------------------- who is at the other end
def _owner(port: int, other: int) -> int:
    """The process that has the connection from this port of this computer to that one (0: none found)."""
    ask = _call("iphlpapi", "GetExtendedTcpTable", w.DWORD, c_void_p, POINTER(w.DWORD), w.BOOL, w.ULONG, c_int, w.ULONG)
    size = w.DWORD(65536)
    for _ in range(4):
        room = ctypes.create_string_buffer(size.value)
        code = ask(room, byref(size), False, 2, 4, 0)                        # IPv4; the connections, each with its process
        if code != 122:
            break
    if code:
        return 0
    rows = memoryview(room.raw)[4:4 + 24 * int.from_bytes(room.raw[:4], "little")]
    for _state, _address, mine, _there, theirs, process in struct.iter_unpack("<6I", rows):
        if (socket.ntohs(mine & 0xFFFF), socket.ntohs(theirs & 0xFFFF)) == (port, other):
            return int(process)
    return 0


def ends_in(sock: "socket.socket", process: int) -> bool:
    """Does this connection inside this computer end in that process? On Windows two programs can listen on one port, also
    those of two people, and ssh does not ask to be the only one. (Elsewhere the first one has it, and this is always so.)"""
    if not NT:
        return True
    here, there = sock.getsockname()[1], sock.getpeername()[1]
    for _ in range(25):
        found = _owner(there, here)
        if found:
            return found == process
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------------------- the way out of a company's network
class _ProxySettings(Structure):
    _fields_ = [("detect", w.BOOL), ("script", c_void_p), ("proxy", c_void_p), ("bypass", c_void_p)]


class _ProxyQuestion(Structure):
    _fields_ = [("flags", w.DWORD), ("detect", w.DWORD), ("script", c_wchar_p), ("reserved", c_void_p), ("more", w.DWORD), ("sign_in", w.BOOL)]


class _ProxyAnswer(Structure):
    _fields_ = [("access", w.DWORD), ("proxy", c_void_p), ("bypass", c_void_p)]


def scripted_proxy(url: str, search: bool = False) -> Optional[str]:
    """The proxy server ("name:port") for this address, where a script (PAC) says which one to take: the script that is set in
    Windows, or with `search` the one that the network itself offers (WPAD), which takes a while to ask for. None when there is none."""
    free = _call("kernel32", "GlobalFree", c_void_p, c_void_p)
    given, answer, script = _ProxySettings(), _ProxyAnswer(), ""
    if _call("winhttp", "WinHttpGetIEProxyConfigForCurrentUser", w.BOOL, POINTER(_ProxySettings))(byref(given)):
        script = ctypes.wstring_at(given.script) if given.script else ""
        for text in (given.script, given.proxy, given.bypass):
            if text:
                free(text)
    if not script and not (search and given.detect):
        return None
    session = _call("winhttp", "WinHttpOpen", c_void_p, c_wchar_p, w.DWORD, c_wchar_p, c_wchar_p, w.DWORD)("asaw-gateway", 1, None, None, 0)
    if not session:
        return None
    try:
        question = _ProxyQuestion(flags=2 if script else 1, detect=0 if script else 3, script=script or None, sign_in=True)
        if not _call("winhttp", "WinHttpGetProxyForUrl", w.BOOL, c_void_p, c_wchar_p, POINTER(_ProxyQuestion), POINTER(_ProxyAnswer))(session, url, byref(question), byref(answer)):
            return None
        found = ctypes.wstring_at(answer.proxy) if answer.access == 3 and answer.proxy else ""
        for text in (answer.proxy, answer.bypass):
            if text:
                free(text)
        return re.split(r"[;\s]+", found.strip())[0] or None                  # the first of a list
    finally:
        _call("winhttp", "WinHttpCloseHandle", w.BOOL, c_void_p)(session)


# ---------------------------------------------------------------------------- who signed a program
class _Guid(Structure):
    _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", c_ubyte * 8)]


class _TrustFile(Structure):
    _fields_ = [("cbStruct", w.DWORD), ("path", c_wchar_p), ("file", w.HANDLE), ("known", c_void_p)]


class _TrustData(Structure):
    _fields_ = [("cbStruct", w.DWORD), ("policy", c_void_p), ("sip", c_void_p), ("ui", w.DWORD), ("revocation", w.DWORD), ("choice", w.DWORD), ("file", POINTER(_TrustFile)),
                ("action", w.DWORD), ("state", w.HANDLE), ("url", c_wchar_p), ("flags", w.DWORD), ("context", w.DWORD), ("settings", c_void_p)]


class _TrustCertificate(Structure):
    _fields_ = [("cbStruct", w.DWORD), ("certificate", c_void_p)]


def publisher(program: Path) -> Optional[str]:
    """The names in the certificate that signed this program ("common name, organisation"), or None when it is not signed or
    Windows does not trust the signature: the file was changed, or the certificate does not lead to an authority Windows knows."""
    verify = _call("wintrust", "WinVerifyTrust", w.LONG, w.HANDLE, POINTER(_Guid), POINTER(_TrustData))
    generic = _Guid(0x00AAC56B, 0xCD44, 0x11D0, (c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
    file = _TrustFile(cbStruct=sizeof(_TrustFile), path=str(program))
    data = _TrustData(cbStruct=sizeof(_TrustData), ui=2, revocation=0, choice=1, file=ctypes.pointer(file), action=1)      # no windows; look, then close
    nobody = w.HANDLE(-1)
    trusted = verify(nobody, byref(generic), byref(data)) == 0
    try:
        if not trusted:
            return None
        chain = _call("wintrust", "WTHelperProvDataFromStateData", c_void_p, w.HANDLE)(data.state)
        signer = _call("wintrust", "WTHelperGetProvSignerFromChain", c_void_p, c_void_p, w.DWORD, w.BOOL, w.DWORD)(chain, 0, False, 0) if chain else None
        first = _call("wintrust", "WTHelperGetProvCertFromChain", POINTER(_TrustCertificate), c_void_p, w.DWORD)(signer, 0) if signer else None
        if not first:
            return None
        ask = _call("crypt32", "CertGetNameStringW", w.DWORD, c_void_p, w.DWORD, w.DWORD, c_char_p, c_wchar_p, w.DWORD)
        names = []
        for oid in (b"2.5.4.3", b"2.5.4.10"):                                # its common name and its organisation
            room = ctypes.create_unicode_buffer(512)
            ask(first.contents.certificate, 3, 0, oid, room, 512)
            names.append(room.value.strip())
        return ", ".join(names) if names[0] else None
    finally:
        data.action = 2
        verify(nobody, byref(generic), byref(data))
