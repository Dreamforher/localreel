import ctypes
import ipaddress
import logging
import os
import socket
from io import BytesIO
from threading import Lock
from time import monotonic

import segno
from fastapi import APIRouter,HTTPException,Response

router=APIRouter(prefix="/api/network")


class SocketAddress(ctypes.Structure):
    _fields_=[("address",ctypes.c_void_p),("length",ctypes.c_int)]


class Unicast(ctypes.Structure):
    pass


Unicast._fields_=[("alignment",ctypes.c_ulonglong),("next",ctypes.POINTER(Unicast)),("socket",SocketAddress)]


class Adapter(ctypes.Structure):
    pass


Adapter._fields_=[
    ("alignment",ctypes.c_ulonglong),("next",ctypes.POINTER(Adapter)),("name",ctypes.c_char_p),
    ("unicast",ctypes.POINTER(Unicast)),("anycast",ctypes.c_void_p),("multicast",ctypes.c_void_p),
    ("dns",ctypes.c_void_p),("suffix",ctypes.c_wchar_p),("description",ctypes.c_wchar_p),
    ("friendly",ctypes.c_wchar_p),("mac",ctypes.c_ubyte*8),("maclen",ctypes.c_ulong),
    ("flags",ctypes.c_ulong),("mtu",ctypes.c_ulong),("iftype",ctypes.c_ulong),("status",ctypes.c_int)]


def interfaces():
    size=ctypes.c_ulong(16384)
    fn=ctypes.windll.iphlpapi.GetAdaptersAddresses
    for _ in range(3):
        buffer=ctypes.create_string_buffer(size.value)
        result=fn(socket.AF_INET,0,None,buffer,ctypes.byref(size))
        if result!=111:
            break
    if result:
        raise OSError(result, "GetAdaptersAddresses failed")
    result=[]
    ptr=ctypes.cast(buffer,ctypes.POINTER(Adapter))
    while ptr:
        a=ptr.contents
        entry=a.unicast
        virtual=any(word in (a.description or "").lower() for word in ("virtual","vpn","vmware","hyper-v","tap-","tailscale"))
        while a.status==1 and entry:
            addr=entry.contents.socket
            if addr.length >= 16 and addr.address and ctypes.c_ushort.from_address(addr.address).value == socket.AF_INET:
                ip=socket.inet_ntoa(ctypes.string_at(addr.address+4,4))
                result.append((ip,a.iftype==71,a.iftype in (6,71) and not virtual))
            entry=entry.contents.next
        ptr=a.next
    return result


def ranked(entries):
    result=[]
    for address,wifi,physical in entries:
        ip=ipaddress.IPv4Address(address)
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            continue
        result.append(((not physical,not wifi,not ip.is_private,int(ip)),address))
    return list(dict.fromkeys(ip for _,ip in sorted(result)))


LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_cache = (0, [], LOOPBACK)
_refresh_lock = Lock()


def _snapshot():
    global _cache
    if monotonic() < _cache[0]:
        return _cache
    with _refresh_lock:
        # Sync network routes and concurrent LAN requests share one enumeration.
        if monotonic() < _cache[0]:
            return _cache
        try:
            entries = ranked(interfaces())
            host = socket.gethostname().lower()
            hosts = LOOPBACK.union(entries, (host, f"{host}.local"))
        except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
            logging.getLogger(__name__).warning("无法读取主机网卡，使用回环地址", exc_info=True)
            entries, hosts = [], LOOPBACK
        _cache = (monotonic() + 5, entries, hosts)
        return _cache


def addresses():
    return _snapshot()[1]


def local_hosts(host=None, *, cached_only=False):
    if host in LOOPBACK:
        return LOOPBACK
    if cached_only:
        snapshot = _cache
        return snapshot[2] if monotonic() < snapshot[0] else None
    return _snapshot()[2]


@router.get("/info")
def info():
    port=int(os.getenv("APP_PORT",8000))
    urls=[f"http://{ip}:{port}" for ip in addresses()]
    local=f"http://127.0.0.1:{port}"
    return {"local":local,"urls":urls,"default":urls[0] if urls else local}


@router.get("/qrcode")
def qr(url:str|None=None):
    n=info()
    selected=url or n["default"]
    if selected not in [*n["urls"],n["local"]]:
        raise HTTPException(400,"选择的地址不属于主机")
    out=BytesIO()
    segno.make_qr(selected).save(out,kind="svg",scale=6,light="white")
    return Response(out.getvalue(),media_type="image/svg+xml")
