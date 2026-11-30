#!/usr/bin/env python3

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEST = Path("/var/lib/pbs-backup-guard/attestation.json")
STORAGE = "example-pbs-storage"
VERIFY = "/usr/local/bin/pbs-backup-verify.py"


def run(*args):
    return subprocess.check_output(
        args, text=True, timeout=90
    )


def fail(message):
    raise RuntimeError(message)


def volumes(config):
    result = {}
    for line in config.splitlines():
        if line.startswith("lxc.mount.entry:"):
            fail("mount LXC non gestito")
        match = re.match(r"^(rootfs|mp\d+):\s*(.+)$", line)
        if match:
            name, value = match.groups()
            if name in result:
                fail("volume duplicato")
            result[name] = value.strip()
    if "rootfs" not in result:
        fail("rootfs assente")
    return result


def main():
    if os.geteuid() != 0:
        fail("esecuzione riservata a root")
    if DEST.is_symlink():
        fail("destinazione non sicura")
    # Impedisce che un'attestazione precedente rimanga utilizzabile
    # se questa raccolta non arriva a completamento.
    DEST.unlink(missing_ok=True)
    verified_output = subprocess.check_output(
        [VERIFY, "--pre-shutdown"],
        text=True,
        timeout=90
    )
    verified_tasks = re.findall(
        r"(?m)^Task:\s*(UPID:\S+)\s*$",
        verified_output
    )
    if len(verified_tasks) != 1:
        fail("UPID del verificatore assente o ambiguo")
    verified_upid = verified_tasks[0]
    node = socket.gethostname().split(".")[0]
    tasks = json.loads(run(
        "pvesh", "get", f"/nodes/{node}/tasks",
        "--typefilter", "vzdump",
        "--limit", "1",
        "--output-format", "json"
    ))
    if not tasks or tasks[0].get("status") != "OK":
        fail("ultimo task vzdump non valido")
    task = tasks[0]
    if task["upid"] != verified_upid:
        fail("task diverso da quello verificato")
    task_log = run("pvenode", "task", "log", task["upid"])
    snapshots = re.findall(
        r"Starting backup:\s+(ct/\d+/\S+)",
        task_log
    )
    ids = [
        line.split()[0]
        for line in run("/usr/sbin/pct", "list").splitlines()[1:]
    ]
    if (
        not ids
        or len(snapshots) != len(ids)
        or {s.split("/")[1] for s in snapshots} != set(ids)
    ):
        fail("snapshot e LXC non corrispondenti")
    records = {}
    for snapshot in snapshots:
        ct = snapshot.split("/")[1]
        volume_id = f"{STORAGE}:backup/{snapshot}"
        historical = volumes(run(
            "/usr/sbin/pvesm", "extractconfig", volume_id
        ))
        current = volumes(run("/usr/sbin/pct", "config", ct))
        if historical != current:
            fail(f"configurazione volumi cambiata: LXC {ct}")
        records[ct] = {
            "snapshot": snapshot,
            "volumes": historical
        }
        print(f"LXC {ct}: configurazione storica conforme")
    # Ricontrolla il task prima di pubblicare l'attestazione.
    latest = json.loads(run(
        "pvesh", "get", f"/nodes/{node}/tasks",
        "--typefilter", "vzdump",
        "--limit", "1",
        "--output-format", "json"
    ))
    if (
        not latest
        or latest[0].get("status") != "OK"
        or latest[0].get("upid") != task["upid"]
    ):
        fail("task vzdump cambiato durante la raccolta")
    if len(records) != len(ids) or set(records) != set(ids):
        fail("raccolta configurazioni incompleta")
    # Ricontrollo finale: stesso task ancora approvato dal verificatore.
    final_output = subprocess.check_output(
        [VERIFY, "--pre-shutdown"],
        text=True,
        timeout=90
    )
    final_tasks = re.findall(
        r"(?m)^Task:\s*(UPID:\S+)\s*$",
        final_output
    )
    if final_tasks != [verified_upid]:
        fail("verifica finale non corrispondente al task iniziale")
    # Ricontrollo dei volumi prima della pubblicazione.
    current_ids = {
        line.split()[0]
        for line in run("/usr/sbin/pct", "list").splitlines()[1:]
    }
    if current_ids != set(records):
        fail("elenco LXC cambiato durante la raccolta")
    for ct, record in records.items():
        current = volumes(run("/usr/sbin/pct", "config", ct))
        if current != record["volumes"]:
            fail(f"volumi cambiati durante la raccolta: LXC {ct}")
    attestation = {
        "version": 1,
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "backup_task": task["upid"],
        "storage": STORAGE,
        "containers": records
    }
    fd, temporary = tempfile.mkstemp(
        prefix=".attestation-",
        dir=DEST.parent
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(attestation, out, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, DEST)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print("Raccolta completata:", len(records), "LXC")
    print("Attestazione storica salvata:", DEST)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(
            f"BLOCCATO: raccolta non completata "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr
        )
        sys.exit(1)
