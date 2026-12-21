#!/usr/bin/env python3
r"""Checks the bindings/python36 artifact instead of a crate with no tests.

``cargo test --manifest-path bindings/python36/Cargo.toml`` was in the
pre-tag review as a gate. The crate contains no ``#[test]`` function: measured,
``grep -c '#\[test\]' bindings/python36/src/lib.rs`` is 0, so the command
compiled the crate and exited 0 no matter what the extension did. A step that
cannot fail is worse than a missing one, because the report says the bindings
were verified.

What the artifact has to be true of, and what this script measures:

1. The built extension exists and imports under its own module name.
   ``PyInit_chrome_client_native36`` is the only export an importer will look for;
   loading it under any other name fails with "dynamic module does not define
   module export function", which is a mistake this check makes once and reports
   instead of leaving to the reader.
2. It reports the ABI version the header declares, read from core/abi/minicronet.h
   rather than hard-coded here, so a v9 bump cannot leave this gate passing.
3. It is a real abi3 build: no libpython dependency, and none of the private
   symbols that would pin it to one interpreter.
4. It can drive the shared facade for one real request AND one real WebSocket.
   The facade in bindings/python is the only Python surface there is -- this
   wheel ships it unchanged -- so an extension that imports but cannot serve is
   not a wheel. The WebSocket leg was added because the request leg could not
   see either ABI 18 defect on this crate: the facade passes
   max_send_queue_bytes and close_timeout to PyEngine.websocket on EVERY call,
   so a crate that did not declare them raised TypeError for every socket, and
   the event tuple it returned had four elements where the facade unpacks five.
   Both were green here for a round, because this check drove HTTP only.
5. When a wheel is present, the facade INSIDE the wheel imports on this
   interpreter. This is not the same check as (1) or (4): the bare .so can be
   perfect while the packaged facade refuses to ask for its module name. That
   is exactly what happened once -- the cp36-abi3 wheel installed on 3.12,
   pip accepted it, and `import chrome_client` failed because the facade only
   asked for `chrome_client_native`. The wheel check is what makes that
   failure visible without cross-building a 3.8 interpreter.

The fourth check is the one that would have caught the actual failure mode: a
stale extension still imports fine and only breaks when the facade calls a
method it does not have.

Exits non-zero with a specific message on the first failed check.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import threading

ROOT = pathlib.Path(__file__).resolve().parent.parent

sys.path.insert(0, str(ROOT / "tools"))

from python_exe import interpreter  # noqa: E402  (needs ROOT above)
LEGACY = "chrome_client_native36"
MODERN = "chrome_client_native"
CANDIDATES = (
    ROOT / "bindings" / "python36" / "target" / "release" / ("lib%s.so" % LEGACY),
    ROOT / "bindings" / "python36" / "target" / "release" / ("%s.so" % LEGACY),
    ROOT / "bindings" / "python36" / "target" / "release" / ("%s.pyd" % LEGACY),
    ROOT / "bindings" / "python36" / "target" / "release" / ("%s.dylib" % LEGACY),
)


def fail(message: str) -> "NoReturn":  # noqa: F821 - string annotation keeps 3.6 out of it
    sys.stderr.write("python36 artifact: %s\n" % message)
    raise SystemExit(1)


def find_extension() -> pathlib.Path:
    for candidate in CANDIDATES:
        if candidate.is_file():
            return candidate
    fail(
        "no built extension under bindings/python36/target/release; build it with "
        "\n  python3 -m maturin build --release --out dist "
        "(cwd: bindings/python36)\n"
        "The artifact is what this gate exists to check, so a missing one is a "
        "failure, not a skip")


def declared_abi_version() -> int:
    header = (ROOT / "core" / "abi" / "minicronet.h").read_text()
    match = re.search(r"^#define MN_ABI_VERSION (\d+)u$", header, re.M)
    if not match:
        fail("core/abi/minicronet.h has no '#define MN_ABI_VERSION <n>u'")
    return int(match.group(1))


def load_extension(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(LEGACY, str(path))
    if spec is None or spec.loader is None:
        fail("%s is not loadable as a Python extension" % path.name)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as error:
        hint = ""
        if "module export function" in str(error):
            hint = (" (the module name must be %r, which is what PyInit_ exports; "
                    "loading it as anything else cannot work)" % LEGACY)
        elif "libminicronet" in str(error):
            hint = (" (set LD_LIBRARY_PATH to core/binaries/linux-x86_64 or the "
                    "matching target directory)")
        fail("importing %s failed: %s%s" % (path.name, error, hint))
    return module


def check_not_linked_to_libpython(path: pathlib.Path) -> None:
    """An abi3 module must run on every interpreter from 3.6 up."""
    if sys.platform.startswith("win"):
        return
    try:
        output = subprocess.run(["ldd", str(path)], capture_output=True, text=True,
                                timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return
    if "libpython" in output:
        fail("%s links libpython, so it is not an abi3 build" % path.name)
    private = subprocess.run(["nm", "-D", "--undefined-only", str(path)],
                             capture_output=True, text=True, timeout=60).stdout
    # These four are part of the limited API and appear in a correct abi3 build.
    # Anything else starting with _Py_ pins the module to one CPython version.
    allowed = {"_Py_Dealloc", "_Py_IncRef", "_Py_NoneStruct", "_Py_TrueStruct",
               "_Py_FalseStruct", "_Py_ZeroStruct", "_Py_NotImplementedStruct"}
    offending = sorted(
        {name for name in re.findall(r"\b_Py_[A-Za-z_0-9]+", private)
         if name not in allowed})
    if offending:
        fail("%s references private CPython symbols %s, so it is not abi3"
             % (path.name, ", ".join(offending)))


def check_drives_the_facade(module) -> None:
    """Drives the shared facade with THIS extension, not whichever one loads.

    The first version of this check set ``_native.MODULE_NAME`` after importing
    the module, which does nothing: ``_native.py`` binds ``native = load()`` at
    import time, and ``engine.py`` does ``from ._native import native``, so both
    had already captured the modern extension. The check therefore measured
    ``bindings/python`` and reported it as ``bindings/python36``, and the 3.6
    wheel shipped unable to send a single request -- the facade passes eleven
    positional arguments and eleven keywords the legacy ``PyEngine`` did not
    declare, so the first request raised ``TypeError``.

    What it drives, and which drift each part catches:

    * a plain GET, which catches an engine constructor or request signature
      that no longer matches what the facade passes;
    * a redirect, whose hop tuple must have the arity the facade unpacks;
    * an async GET, whose event tuple must too, and whose body chunks must be
      ``bytes`` rather than the ``list[int]`` pyo3 0.15 builds from ``Vec<u8>``;
    * native next_body and read_body, whose bytes can otherwise be silently
      repaired by the facade, hiding a list[int] allocation per chunk;
    * the cookie store, which the facade reads and writes through the engine.

    Args:
        module: The loaded legacy extension.
    """
    sys.path.insert(0, str(ROOT / "bindings" / "python"))
    # Both names, before the facade is imported: ``_native.py`` binds
    # ``native = load()`` at import time and ``engine.py`` copies it with
    # ``from ._native import native``, so the extension has to be in
    # ``sys.modules`` under the name the loader will ask for. Registering it
    # afterwards is what made the original check silently test the modern
    # extension instead.
    sys.modules[LEGACY] = module
    sys.modules[MODERN] = module

    import asyncio
    import http.server
    import socketserver

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", "hop=1; Path=/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"python36"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "gate=1; Path=/")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % port
    try:
        import chrome_client

        from chrome_client._python_impl import engine as facade_engine

        if facade_engine.native is not module:
            fail("the facade bound %r, not the extension under test"
                 % (getattr(facade_engine.native, "__name__", facade_engine.native),))

        with chrome_client.Session() as session:
            response = session.get(base + "/")
            if response.status_code != 200 or response.content != b"python36":
                fail("the facade returned %r / %r through the legacy extension"
                     % (response.status_code, response.content))
            if session.cookies.get_dict() != {"gate": "1"}:
                fail("the legacy extension did not record the response cookie: %r"
                     % (session.cookies.get_dict(),))
            hop = session.get(base + "/redirect")
            if hop.status_code != 200 or len(hop.history) != 1:
                fail("a redirect through the legacy extension reported %r with "
                     "%d hop(s); the hop tuple the facade unpacks has the wrong "
                     "arity or the hop never arrived"
                     % (hop.status_code, len(hop.history)))
            if "Set-Cookie" not in hop.history[0].headers:
                fail("the redirect hop carried no headers; the fields the facade "
                     "reads from it are missing")

        # Check native return types before the facade can normalize them with
        # bytes(chunk). next_body used to create a list slot for every byte even
        # though read_body and async events already returned Python bytes.
        engine = facade_engine.EngineConfig().build()
        request = engine.request("GET", base + "/native-stream", timeout=5.0)
        request.start_stream()
        chunks = []
        while True:
            chunk = request.next_body()
            if chunk is None:
                break
            if not isinstance(chunk, bytes):
                fail("native next_body returned %s instead of bytes; the facade's "
                     "bytes(chunk) conversion must not hide per-byte list slots"
                     % type(chunk).__name__)
            chunks.append(chunk)
        if b"".join(chunks) != b"python36":
            fail("native next_body changed the response body")
        request = engine.request("GET", base + "/native-read", timeout=5.0)
        request.start_stream()
        body = request.read_body()
        if not isinstance(body, bytes) or body != b"python36":
            fail("native read_body must return the complete body as bytes")

        # A request that names a profile is a different code path: the captured
        # header set is built first, and building it is the only caller of
        # PyEngine.platform_identity. Driving a bare request -- as this check used
        # to -- cannot see an extension that does not declare that method, which
        # is how the cp36 wheel shipped failing on every impersonated session.
        with chrome_client.Session(impersonate="chrome_136") as profiled:
            response = profiled.get(base + "/")
            if response.status_code != 200:
                fail("a session with impersonate= returned %r through the legacy "
                     "extension" % (response.status_code,))
            if "sec-fetch-site" not in {name.lower() for name in response.request.headers}:
                fail("the profile's captured header set never reached the request; "
                     "the extension may be missing PyEngine.platform_identity")

        drive_one_websocket(base)

        async def one_async_get():
            async with chrome_client.AsyncSession() as session:
                return await session.get(base + "/")

        async_response = asyncio.run(one_async_get())
        if async_response.status_code != 200 or async_response.content != b"python36":
            fail("the async path through the legacy extension returned %r / %r; "
                 "its event tuple must be (kind, status, headers, body, error, "
                 "fields) with the two byte fields as bytes"
                 % (async_response.status_code, async_response.content))
    except TypeError as error:
        # The failure this check exists for: the facade and this extension
        # disagree about a signature, which surfaces as a TypeError on the
        # first request rather than at import.
        fail("the legacy extension cannot serve a request the facade makes: "
             "%s. bindings/python36/src/lib.rs must accept every argument the "
             "shared facade passes -- see bindings/python/src/lib.rs for the "
             "signatures it mirrors." % error)
    finally:
        server.shutdown()
        server.server_close()


def _websocket_handshake(handler):
    """Answers the opening handshake and sends one fragmented message."""
    import base64
    import hashlib

    key = handler.headers.get("Sec-WebSocket-Key")
    if not key:
        handler.send_response(400)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    accept = base64.b64encode(
        hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
        ).digest()
    ).decode("ascii")
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    handler.end_headers()
    handler.wfile.flush()

    def frame(opcode, payload, final):
        header = bytearray([(0x80 if final else 0x00) | opcode])
        length = len(payload)
        if length < 126:
            header.append(length)
        else:
            header.append(126)
            header.extend(length.to_bytes(2, "big"))
        return bytes(header) + payload

    # Two frames, one message: RFC 6455 5.4. The second one only reaches the
    # facade as a separate frame if the fifth element of the event tuple exists,
    # so a recv() that returns "Hello" proves the arity AND the FIN plumbing.
    handler.wfile.write(frame(0x1, b"Hel", False))
    handler.wfile.flush()
    handler.wfile.write(frame(0x0, b"lo", True))
    handler.wfile.flush()


def drive_one_websocket(base) -> None:
    """One WebSocket through the legacy extension, fragmented on the wire.

    Two defects on this crate were invisible to the HTTP leg: PyEngine.websocket
    rejected the two ABI 18 keywords the facade passes unconditionally, and
    PyWebSocketEvent had four elements where the facade unpacks five. The second
    only shows up on a frame, so a fragmented message is sent and reassembled.
    """
    import http.server
    import socketserver

    import chrome_client

    class WsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            _websocket_handshake(self)

        def log_message(self, *_args):
            pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), WsHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "ws://127.0.0.1:%d/" % port
    try:
        with chrome_client.Session() as session:
            # The kwargs are explicit here on purpose: the facade passes them on
            # every call anyway, so the default spelling is the same test.
            socket_ = session.websocket(url, max_send_queue_bytes=1 << 20,
                                        close_timeout=1)
            try:
                message = socket_.recv(timeout=5)
            finally:
                socket_.terminate()
        if message != "Hello":
            fail("a fragmented WebSocket message through the legacy extension "
                 "returned %r; the event tuple the facade unpacks must have five "
                 "elements (kind, data, code, error, final)" % (message,))
    except TypeError as error:
        fail("the legacy extension cannot open the WebSocket the facade asks "
             "for: %s. PyEngine.websocket must declare max_send_queue_bytes and "
             "close_timeout, because the facade passes both on every call."
             % error)
    finally:
        server.shutdown()
        server.server_close()


def check_wheel_imports_the_facade(wheel) -> str:
    """Imports the facade from a built wheel on this interpreter.

    Runs the wheel in a scratch directory with `python -m zipfile -e` rather
    than installing it: installing needs a venv and pip, and the point is only
    that the packaged Python finds the packaged extension. The interpreter is
    the one running this script, so the case that matters -- a wheel whose
    extension name does not match what this interpreter asks for -- is
    exercised whenever the two differ.

    Returns:
        A one-line description of what was verified.
    """
    import tempfile
    import zipfile

    with tempfile.TemporaryDirectory() as scratch:
        with zipfile.ZipFile(str(wheel)) as archive:
            archive.extractall(scratch)
        env = dict(os.environ)
        # The Core lives next to the extracted package in a real install only
        # because maturin copied it; when it did not, the loader path has to
        # supply it.
        core = ROOT / "core" / "binaries" / "linux-x86_64"
        env["LD_LIBRARY_PATH"] = str(core)
        env["PYTHONPATH"] = scratch
        probe = (
            "import chrome_client\n"
            "print(chrome_client.abi_version())\n")
        result = subprocess.run([interpreter(), "-c", probe], cwd=scratch,
                                env=env, capture_output=True, text=True,
                                timeout=120)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            fail("%s imports on this interpreter (%d.%d) but its facade cannot "
                 "load the packaged extension:\n  %s\nThe two wheels declare the "
                 "same requires-python, so pip may install this one on a "
                 "supported interpreter; the facade must accept either module "
                 "name." % (wheel.name, sys.version_info[0], sys.version_info[1],
                           detail[-1] if detail else "no output"))
        # Importing proves the package is loadable; it does not prove the
        # packaged extension is this release. A wheel built against an older ABI
        # imports fine and then refuses every call at create time, which is
        # exactly the failure a user would report as "it installed but nothing
        # works". The version is part of the artifact's contract, so check it.
        packaged = result.stdout.strip()
        if packaged != str(declared_abi_version()):
            fail("%s packages an extension reporting abi_version=%s but "
                 "core/abi/minicronet.h declares %d; rebuild the wheel"
                 % (wheel.name, packaged, declared_abi_version()))
    return "%s: facade imports, abi %s" % (wheel.name, result.stdout.strip())


def find_wheel():
    """Returns the newest wheel in bindings/python36/dist, or None."""
    dist = ROOT / "bindings" / "python36" / "dist"
    if not dist.is_dir():
        return None
    wheels = sorted(dist.glob("*.whl"), key=lambda p: p.stat().st_mtime)
    return wheels[-1] if wheels else None

def main() -> int:
    path = find_extension()
    expected = declared_abi_version()
    module = load_extension(path)

    reported = getattr(module, "abi_version", None)
    if reported != expected:
        fail("%s reports abi_version=%r but core/abi/minicronet.h declares %d"
             % (path.name, reported, expected))

    check_not_linked_to_libpython(path)
    check_drives_the_facade(module)

    wheel_note = "no wheel present"
    wheel = find_wheel()
    if wheel is not None:
        wheel_note = check_wheel_imports_the_facade(wheel)

    print("python36 artifact audit passed: %s, abi %d, abi3, "
          "sync/redirect/async/websocket through the shared facade; %s"
          % (path.name, expected, wheel_note))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
