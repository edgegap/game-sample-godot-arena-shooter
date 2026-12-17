#!/usr/bin/env python3
"""Sets up the Edgegap side of this sample through the Edgegap API, no dashboard needed:

  registry -> short-lived credentials -> docker push -> app + version -> matchmaker (start, URL + token)

  export EDGEGAP_API_TOKEN="token <your API token>"    # dashboard: User Settings > Tokens
  python scripts/edgegap-setup.py --image edgegap-arena-shooter:local

Options:
  --image <local image>   push it (build it first: see EDGEGAP.md). Without it the app and matchmaker
                          still get set up and point at --tag.
  --tag <tag>             image tag and app version name, default: UTC YYYYMMDD-HHMM
  --app <name>            default: godot-arena-shooter
  --name <name>           matchmaker instance name, default: godot-arena-shooter (reused if it exists)
  --only registry|matchmaker   do one half (default: everything)
  --delete                stop and delete the matchmaker instance

Idempotent: reuses the registry, app, version (its image tag is updated) and the matchmaker.
The matchmaker URL and token are printed only, never written to tracked files. Python 3.8+, stdlib only.
"""
import argparse, json, os, subprocess, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = os.environ.get("EDGEGAP_API_URL", "https://api.edgegap.com")
MM = "/v3/managed-services/matchmaking/instances"

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--image", default=os.environ.get("IMAGE"))
ap.add_argument("--tag", default=os.environ.get("EDGEGAP_TAG") or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M"))
ap.add_argument("--app", default=os.environ.get("EDGEGAP_APP", "godot-arena-shooter"))
ap.add_argument("--name", default=os.environ.get("EDGEGAP_NAME", "godot-arena-shooter"))
ap.add_argument("--only", choices=["all", "registry", "matchmaker"], default="all")
ap.add_argument("--delete", action="store_true")
o = ap.parse_args()

auth = os.environ.get("EDGEGAP_API_TOKEN", "")
if not auth:
    sys.exit('Set EDGEGAP_API_TOKEN (the value starts with "token ").')
if not auth.startswith(("token ", "Bearer ")):
    auth = "token " + auth


def call(method, path, body=None, ok=()):
    req = urllib.request.Request(API + path, method=method, headers={"Authorization": auth, "Content-Type": "application/json"},
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text, status = r.read().decode(), r.status
    except urllib.error.HTTPError as e:
        text, status = e.read().decode(), e.code
        if status not in ok:
            raise RuntimeError(f"{method} {path} -> {status} {text[:400]}")
    return status, (json.loads(text) if text else {})


def run(cmd, stdin=None, must=True):
    r = subprocess.run(cmd, input=stdin, text=True)
    if r.returncode != 0 and must:
        raise RuntimeError(f"{cmd[0]} {cmd[1]} failed")
    return r.returncode


def registry_and_version():
    _, reg = call("POST", "/v3/container-registry")
    host = reg.get("registry_host") or reg.get("registry_url") or "registry.edgegap.com"
    project = reg["project"]
    print(f"Registry: {host}/{project}")
    icon = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    call("POST", "/v1/app", {"name": o.app, "is_active": True, "image": icon}, ok=(409,))
    print(f"App: {o.app}")
    if o.image:
        _, cred = call("POST", "/v3/container-registry/short-lived-credentials", {"label": "arena-shooter-setup"})
        remote = f"{host}/{project}/{o.app}:{o.tag}"
        try:
            run(["docker", "tag", o.image, remote])
            for attempt in range(1, 5):  # a new credential can take a few seconds to be accepted
                run(["docker", "login", host, "--username", cred["username"], "--password-stdin"], cred["secret"])
                if run(["docker", "push", remote], must=attempt >= 4) == 0:
                    break
                time.sleep(5)
        finally:
            call("DELETE", f"/v3/container-registry/short-lived-credentials/{cred['id']}", ok=(404,))
            subprocess.run(["docker", "logout", host], capture_output=True)
    else:
        print("No --image given: the version points at the tag you pass; push the image yourself or re-run with --image.")
    tag_only = {"docker_tag": o.tag, "docker_image": f"{project}/{o.app}"}
    st, _ = call("PATCH", f"/v1/app/{o.app}/version/{o.tag}", tag_only, ok=(404,))
    if st == 404:
        call("POST", f"/v1/app/{o.app}/version", {
            "name": o.tag, "is_active": True, "docker_repository": host, "registry_profile": "Edgegap", **tag_only,
            "req_cpu": 512, "req_memory": 1024, "req_video": 0, "max_duration": 30,
            "ports": [{"port": 7000, "protocol": "WS", "to_check": True, "tls_upgrade": True, "name": "gameport"}],
        })
    print(f"Version: {o.tag}")


def matchmaker():
    _, lst = call("GET", MM + "?limit=100")
    inst = next((i for i in lst.get("data", []) if i["name"] == o.name), None)
    if o.delete:
        if not inst:
            return print(f"Matchmaker '{o.name}' not found")
        if inst.get("status") != "stopped":
            call("POST", f"{MM}/{inst['id']}/stop", ok=(409,))
            for _ in range(60):
                if call("GET", f"{MM}/{inst['id']}")[1].get("status") == "stopped":
                    break
                time.sleep(5)
        call("DELETE", f"{MM}/{inst['id']}")
        return print(f"Matchmaker '{o.name}' deleted")
    if not inst:
        config = json.loads((ROOT / "edgegap" / "matchmaker-config.json").read_text())
        config.pop("version", None)  # the service version is set on the instance
        for p in config["profiles"].values():
            p["application"] = {"name": o.app, "version": o.tag}
        _, inst = call("POST", MM, {"name": o.name, "description": "Edgegap Arena Shooter sample", "config": config,
                                    "tier": "free", "location": None, "service_version": "3.3.3"})
        print(f"Matchmaker '{o.name}' created")
    else:
        print(f"Matchmaker '{o.name}' reused (it keeps the app version it was created with)")
    if inst.get("status") != "running":
        call("POST", f"{MM}/{inst['id']}/start", ok=(409,))
    access = {}
    for _ in range(60):
        _, access = call("GET", f"{MM}/{inst['id']}/access", ok=(404, 409))
        if access.get("url"):
            break
        time.sleep(5)
    if not access.get("url"):
        raise RuntimeError("The matchmaker did not start in time.")
    print(f"\nMatchmaker URL:   {access['url']}")
    print(f"Matchmaker token: {access['token']}")
    print("Set EDGEGAP_MATCHMAKER_URL and EDGEGAP_MATCHMAKER_TOKEN when launching the client (or edit src/client/edgegap/edgegap_settings.gd).")
    print("Free-tier matchmakers run 3 hours; run this script again to start it again.")


try:
    if o.delete:
        matchmaker()
    else:
        if o.only != "matchmaker":
            registry_and_version()
        if o.only != "registry":
            matchmaker()
except Exception as e:  # noqa: BLE001
    sys.exit(str(e))
