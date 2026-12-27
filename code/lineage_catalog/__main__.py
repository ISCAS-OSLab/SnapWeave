# SPDX-License-Identifier: Apache-2.0
"""Explicit catalog operations; deletion requires --execute."""
import argparse
import json
import sys

from .catalog import Catalog, ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    sub = parser.add_subparsers(dest="operation", required=True)
    register = sub.add_parser("register")
    register.add_argument("target")
    register.add_argument("memory_file", nargs="?", help="memory file path (default: look up the snapshot ID in local Cube storage)")
    register.add_argument("--parent")
    cohort = sub.add_parser("build")
    cohort.add_argument("targets", nargs="+")
    sub.add_parser("inspect")
    restore = sub.add_parser("restore")
    restore.add_argument("target")
    restore.add_argument("--timeout", type=int, default=1800)
    delete = sub.add_parser("delete")
    delete.add_argument("target")
    delete.add_argument("--remove-original", action="store_true")
    delete.add_argument("--cube", action="store_true", help="also call Cube's snapshot-delete API")
    delete.add_argument("--lease-timeout", type=float, default=30)
    delete.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    catalog = Catalog(args.root)
    if args.operation == "register":
        output = {"source_id": catalog.register(args.target, args.memory_file, parent=args.parent)}
    elif args.operation == "build":
        output = catalog.build_cohort(args.targets)
    elif args.operation == "inspect":
        output = catalog.inspect()
    elif args.operation == "restore":
        sys.path.insert(0, str(ROOT / "sdk/python"))
        sandbox = catalog.create_sandbox(args.target, timeout=args.timeout)
        output = {"sandbox_id": sandbox.sandbox_id}
    elif not args.execute:
        state = catalog.inspect()
        sources = {s["id"] for s in state["sources"] if s["owner"] == args.target}
        output = {"execute": False, "target": args.target,
                  "affected": [d for d in state["dependencies"] if d["source"] in sources]}
    else:
        remove = None
        if args.cube:
            sys.path.insert(0, str(ROOT / "sdk/python"))
            from cubesandbox import Sandbox
            from cubesandbox._exceptions import TemplateNotFoundError

            def remove(target):
                try:
                    Sandbox.delete_snapshot(target)
                except TemplateNotFoundError:
                    pass  # Retrying a journalled, already completed platform delete.
        output = catalog.delete(args.target, remove_original=args.remove_original,
                                remove_snapshot=remove, lease_timeout=args.lease_timeout)
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
