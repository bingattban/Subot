"""Explicit operator-only live relay preflight. Never called automatically.

Uses the existing relay settings parser and HTTPS-only exact route. The
default probes cannot call the upstream provider. An optional, explicitly
authorized upstream probe uses the existing bounded metadata client.
"""
import argparse
import http.client
import json
import os
import ssl
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cloudflare_core import RelaySettings, RelayFailure, podnapisi_search

MAX_ERROR_BYTES = 4096


def load_settings(env=None):
    # Deliberately does not enable the application. Only this explicit
    # command may probe the configured endpoint while the bot is disabled.
    values = dict(os.environ if env is None else env)
    values["SUBOT_CLOUDFLARE_ENABLED"] = "1"
    return RelaySettings.from_env(values)


def rejected(settings, method, path, status, code, *, authenticated=False):
    if not settings.usable():
        return False
    headers = {"Accept":"application/json","Accept-Encoding":"identity",
               "Content-Type":"application/json"}
    if authenticated:
        headers["Authorization"] = "Bearer " + settings.token
    conn = None
    try:
        conn = http.client.HTTPSConnection(settings.host,timeout=settings.timeout,
                                            context=ssl.create_default_context())
        # Invalid operation: never contains a valid upstream request.
        conn.request(method,path,body=b'{}' if method=="POST" else None,headers=headers)
        response = conn.getresponse()
        raw = response.read(MAX_ERROR_BYTES+1)
        return (response.status == status and len(raw)<=MAX_ERROR_BYTES
                and (response.getheader("Content-Type") or "").split(";")[0].strip().lower()=="application/json"
                and "no-store" in (response.getheader("Cache-Control") or "").lower()
                and json.loads(raw)=={"error":code})
    except (OSError,ValueError,TypeError,RecursionError,http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def checks(settings):
    if not settings.usable():
        return {"configuration":False}
    results = {
        "configuration": True,
        "wrong_route_rejected": rejected(settings,"POST","/v1/relay?probe=1",404,"route"),
        "wrong_method_rejected": rejected(settings,"GET","/v1/relay",405,"method"),
        "missing_auth_rejected": rejected(settings,"POST","/v1/relay",401,"auth"),
    }
    # Never send the bearer credential unless the unauthenticated endpoint
    # first exhibits the expected rejection behavior.
    results["authenticated_invalid_operation_rejected"] = (
        all(results.values()) and rejected(settings,"POST","/v1/relay",400,"operation",authenticated=True))
    return results


def main(argv=None):
    parser=argparse.ArgumentParser(description="Subot relay preflight (no upstream by default)")
    parser.add_argument("--upstream",action="store_true",
                        help="Explicitly authorize one legitimate Podnapisi metadata request")
    parser.add_argument("--title")
    parser.add_argument("--year",type=int)
    args=parser.parse_args(argv)
    if args.upstream != bool(args.title and args.year) or (not args.upstream and
            (args.title is not None or args.year is not None)):
        parser.error("Use --upstream with both --title and --year, or no options")
    settings=load_settings()
    results=checks(settings)
    if args.upstream:
        results["upstream_metadata"]=False
        if all(value for key,value in results.items() if key!="upstream_metadata"):
            try:
                podnapisi_search(settings,{"keywords":args.title,"year":args.year,
                                          "movie_type":"movie","page":1,"language":"ar"})
                results["upstream_metadata"]=True
            except RelayFailure:
                pass
    for name,passed in results.items():
        print(name+": "+("PASS" if passed else "FAIL"))
    if not args.upstream:
        print("upstream_metadata: NOT_TESTED")
    return 0 if all(results.values()) else 1


if __name__=="__main__":
    raise SystemExit(main())
