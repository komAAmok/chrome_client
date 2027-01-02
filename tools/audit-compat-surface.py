#!/usr/bin/env python3
"""Pins the accepted keyword surface of Session / AsyncSession.

0.3.0 removed the curl_cffi keywords this Core cannot honour -- ja3, akamai,
perk, interface, doh_url, curl_options, max_recv_speed, max_redirects,
dns_over_tls, dns_padding, quote, thread, debug -- plus referer, which the
Referer header already covers. They were accepted-and-refused or
accepted-and-ignored, and this project is a Chromium-backed fingerprint client,
not a libcurl drop-in.

Removing them is only half the job: without this gate the next "let us accept it
for compatibility" change puts them back, and nothing notices. So every keyword
the four entry points accept must appear in SURFACE with a verdict, and every
verdict must describe a keyword that still exists:

  ENGINE   reaches the Core through the engine configuration
  REQUEST  forwarded on each request (options dict, per-call flags)
  FACADE   handled entirely by the facade (containers, hooks, auth, env)

A keyword with no verdict fails, a verdict whose keyword is gone fails, and a
name on REMOVED that reappears in a signature fails.

Chromium owns connection pools and Session.request owns retries, so the default
HTTPAdapter marker accepts no pool/retry settings. Its six requests hooks stay
available for custom adapter subclasses.

    python3 tools/audit-compat-surface.py
    python3 tools/audit-compat-surface.py --verbose
"""

from __future__ import annotations

import argparse
import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
IMPL = ROOT / "bindings" / "python" / "chrome_client" / "_python_impl"
SESSIONS = IMPL / "sessions.py"
ADAPTERS = IMPL / "adapters.py"

# Chromium owns connection pools and Session.request owns retry policy. The
# marker adapter has no ignored pool/retry arguments.
# Subclass hooks that requests' adapter protocol defines; a custom adapter
# overrides them, so their absence is a break even though we never call them.
ADAPTER_HOOKS = ("init_poolmanager", "proxy_manager_for", "cert_verify",
                 "build_response", "send", "close")

REMOVED_VERBS = frozenset({"trace", "query"})
REMOVED_SESSION_METHODS = REMOVED_VERBS | {"upkeep"}

# keyword -> verdict
SURFACE = {
    # ---- engine-level: the value lands in EngineConfig and builds the engine
    "impersonate": "ENGINE",
    "proxy": "ENGINE",
    "proxies": "ENGINE",
    "proxy_auth": "ENGINE",
    "verify": "ENGINE",
    "cert": "ENGINE",
    "user_agent": "ENGINE",
    "accept_language": "ENGINE",
    "http_version": "ENGINE",
    "cache": "ENGINE",
    "host_mapping": "ENGINE",
    "dns_nameservers": "ENGINE",
    "doh_template": "ENGINE",
    "dns_secure_mode": "ENGINE",
    "dns_rotate": "ENGINE",
    "hsts_bypass": "ENGINE",
    "proxy_chain": "ENGINE",
    "platform": "ENGINE",
    "max_sockets_per_group": "ENGINE",
    # ---- per request: resolved into the options dict or a per-call flag
    "method": "REQUEST",
    "url": "REQUEST",
    "data": "REQUEST",
    "json": "REQUEST",
    "content": "REQUEST",
    "files": "REQUEST",
    "cache_mode": "REQUEST",
    "priority": "REQUEST",
    "content_callback": "REQUEST",
    "timeout": "REQUEST",
    "allow_redirects": "REQUEST",
    "max_response_bytes": "REQUEST",
    "stream": "REQUEST",
    "retry": "REQUEST",
    "discard_cookies": "REQUEST",
    "header_policy": "REQUEST",
    # Facade-only: it selects which measured header context the injector
    # applies; no ABI field carries it and the Core never sees the name.
    "request_context": "FACADE",
    # Facade-only: it widens which caller names header_policy="profile" keeps.
    # No ABI field carries it, and the Core never sees the list.
    "header_allow": "FACADE",
    "extra_fp": "REQUEST",
    "strip_authorization": "REQUEST",
    "take_body_buffers": "REQUEST",
    "max_clients": "REQUEST",
    # Body-lifetime stream budget, resolved by the asyncio facade; no ABI field.
    "max_active_streams": "REQUEST",
    # Facade policy hint: a learned endpoint size can select no_store; this
    # does not configure Chromium's cache or cap the response body.
    "cache_max_bytes": "FACADE",
    # ---- facade only: containers, hooks, auth, environment
    "headers": "FACADE",
    "cookies": "FACADE",
    "params": "FACADE",
    "auth": "FACADE",
    "hooks": "FACADE",
    "trust_env": "FACADE",
    "base_url": "FACADE",
    "default_headers": "FACADE",
    "default_encoding": "FACADE",
    "raise_for_status": "FACADE",
    "response_class": "FACADE",
    "max_engines": "FACADE",
}

#: Removed in 0.3.0. A signature that accepts one of these again is a
#: regression, not a feature: the Core cannot honour them, and this project
#: does not promise curl_cffi's keyword set.
REMOVED = (
    "ja3", "akamai", "perk", "interface", "doh_url", "curl_options",
    "max_recv_speed", "max_redirects", "dns_over_tls", "dns_padding",
    "quote", "thread", "debug", "referer", "multipart",
    "accept_encoding",
)

ENTRY_POINTS = (
    ("BaseSession", "__init__"),
    ("AsyncSession", "__init__"),
    ("Session", "request"),
    ("AsyncSession", "request"),
)


def parameters():
    """{entry point: [parameter names]} for the four entry points."""
    tree = ast.parse(SESSIONS.read_text(encoding="utf-8"))
    found = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for klass, method in ENTRY_POINTS:
                if node.name == klass and item.name == method:
                    found["%s.%s" % (klass, method)] = [
                        argument.arg for argument in item.args.args][1:]
    return found


def adapter_surface():
    """Returns (__init__ keywords, hook names) for the facade HTTPAdapter."""
    tree = ast.parse(ADAPTERS.read_text())
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "HTTPAdapter":
            continue
        keywords = None
        hooks = set()
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            hooks.add(item.name)
            if item.name == "__init__":
                arguments = item.args
                keywords = [argument.arg for argument in arguments.args[1:]]
                keywords += [argument.arg for argument in arguments.kwonlyargs]
                if arguments.vararg is not None:
                    keywords.append("*" + arguments.vararg.arg)
                if arguments.kwarg is not None:
                    keywords.append("**" + arguments.kwarg.arg)
        return keywords, hooks
    return None, set()


def removed_method_failures():
    """Checks runtime definitions and public exports for removed methods."""
    failures = []
    methods = (ast.FunctionDef, ast.AsyncFunctionDef)
    sessions = ast.parse(SESSIONS.read_text(encoding="utf-8"))
    for node in sessions.body:
        if isinstance(node, ast.ClassDef) and node.name in (
                "BaseSession", "Session", "AsyncSession"):
            for method in node.body:
                if isinstance(method, methods) and method.name in REMOVED_SESSION_METHODS:
                    failures.append(f"{node.name}.{method.name}: removed method reintroduced")
    api = ast.parse((IMPL / "api.py").read_text(encoding="utf-8"))
    for node in api.body:
        if isinstance(node, methods) and node.name in REMOVED_VERBS:
            failures.append(f"api.{node.name}: removed method reintroduced")
    package = ast.parse((IMPL / "__init__.py").read_text(encoding="utf-8"))
    for node in package.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "__all__"
                for target in node.targets):
            for name in sorted(REMOVED_VERBS.intersection(ast.literal_eval(node.value))):
                failures.append(f"package.{name}: removed export reintroduced")
    return failures


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    if not SESSIONS.is_file():
        print("audit-compat-surface: missing %s" % SESSIONS, file=sys.stderr)
        return 1
    entries = parameters()
    missing = [name for klass, method in ENTRY_POINTS
               if "%s.%s" % (klass, method) not in entries
               for name in ["%s.%s" % (klass, method)]]
    if missing:
        print("audit-compat-surface: cannot read %s" % ", ".join(missing),
              file=sys.stderr)
        return 1

    accepted = set()
    for names in entries.values():
        accepted.update(names)

    failures = []
    # 1. Every accepted keyword needs a verdict.
    for name in sorted(accepted - set(SURFACE)):
        failures.append(
            "%s: accepted but has no verdict. Decide whether it reaches the "
            "Core, the request, or the facade only, record it in SURFACE, and "
            "update README.md's compatibility table" % name)
    # 2. A verdict must not outlive the keyword.
    for name in sorted(set(SURFACE) - accepted):
        failures.append("%s: has a verdict but no entry point accepts it" % name)
    # 3. The removed keywords stay removed.
    for name in REMOVED:
        if name in accepted:
            failures.append(
                "%s: was removed in 0.3.0 because the Core cannot honour it, "
                "and it is accepted again" % name)

    # 4. The marker adapter accepts no ignored pool/retry configuration.
    keywords, hooks = adapter_surface()
    if keywords is None:
        failures.append("adapters.py: HTTPAdapter or its __init__ is gone")
    else:
        if keywords:
            failures.append(
                "HTTPAdapter.__init__: pool/retry arguments reintroduced: %s"
                % ", ".join(keywords))
        for name in ADAPTER_HOOKS:
            if name not in hooks:
                failures.append(
                    "HTTPAdapter.%s: missing. A subclass overriding it "
                    "would break at super().__init__ even though this "
                    "facade never calls it" % name)

    failures.extend(removed_method_failures())

    if failures:
        print("compat surface audit FAILED:", file=sys.stderr)
        for failure in failures:
            print("  " + failure, file=sys.stderr)
        return 1

    if args.verbose:
        for name in sorted(accepted):
            print("  %-24s %s" % (name, SURFACE[name]))
        print()
    counts = {}
    for verdict in SURFACE.values():
        counts[verdict] = counts.get(verdict, 0) + 1
    print("compat surface audit passed: %d keyword(s) across %d entry points "
          "(ENGINE %d, REQUEST %d, FACADE %d), %d removed keyword(s) absent"
          % (len(accepted), len(entries), counts.get("ENGINE", 0),
             counts.get("REQUEST", 0), counts.get("FACADE", 0), len(REMOVED)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
