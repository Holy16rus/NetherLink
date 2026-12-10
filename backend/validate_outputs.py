"""Validate generated NetherLink artifacts before branch deployment.

The generator is allowed to produce many protocols and optional files, but a
bad YAML or a broken proxy-group reference must never reach a subscription
branch.  This command is intentionally independent of the pipeline so CI can
run it as a final gate after either generate, recheck, or whitelist.

Run:
    python -m backend.validate_outputs
    python -m backend.validate_outputs --whitelist
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import yaml

from backend.verify import find_mihomo


ROOT = Path(__file__).resolve().parent.parent


def _mihomo_check(path: Path) -> None:
    mihomo = find_mihomo()
    if not mihomo:
        raise RuntimeError("mihomo не найден — нельзя подтвердить валидность Clash-конфига")
    result = subprocess.run(
        [mihomo, "-t", "-f", str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        details = (result.stdout + "\n" + result.stderr).strip()
        raise RuntimeError(f"mihomo отверг {path.name}: {details[-2000:]}")


def _check_clash(path: Path, minimum: int = 1) -> int:
    data = yaml.safe_load(path.read_text("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("proxies"), list):
        raise ValueError(f"{path.name}: отсутствует список proxies")
    count = len(data["proxies"])
    if count < minimum:
        raise ValueError(f"{path.name}: слишком мало прокси ({count} < {minimum})")
    if data.get("mode") != "rule":
        raise ValueError(f"{path.name}: mode должен быть rule, получен {data.get('mode')!r}")
    proxy_rows = [p for p in data["proxies"] if isinstance(p, dict)]
    names = {str(p.get("name")) for p in proxy_rows}
    if len(proxy_rows) != count or len(names) != count or "None" in names or "" in names:
        raise ValueError(f"{path.name}: неуникальные или пустые имена прокси")
    for proxy in proxy_rows:
        for field in ("type", "server", "port"):
            if not proxy.get(field):
                raise ValueError(f"{path.name}: прокси {proxy.get('name')!r} без поля {field}")
        if not isinstance(proxy["port"], int) or not 1 <= proxy["port"] <= 65535:
            raise ValueError(f"{path.name}: неверный порт у {proxy.get('name')!r}")
    group_names = {str(g.get("name")) for g in data.get("proxy-groups", [])}
    for group in data.get("proxy-groups", []):
        for member in group.get("proxies", []):
            if member not in names and member not in {"DIRECT", "REJECT"} and member not in group_names:
                raise ValueError(f"{path.name}: группа {group.get('name')} ссылается на {member}")
    for rule in data.get("rules", []):
        if isinstance(rule, str) and rule.count(",") >= 2:
            target = rule.rsplit(",", 1)[-1].strip().strip('"')
            if target not in names and target not in {"DIRECT", "REJECT"} and target not in group_names:
                raise ValueError(f"{path.name}: правило ссылается на {target}")
    _mihomo_check(path)
    return count


def _check_json(path: Path) -> None:
    json.loads(path.read_text("utf-8"))


def _check_whitelist() -> list[str]:
    yaml_path = ROOT / "NetherLink-WhiteList.yaml"
    txt_path = ROOT / "NetherLink-WhiteList.txt"
    meta_path = ROOT / "whitelist-meta.json"
    for path in (yaml_path, txt_path, meta_path):
        if not path.is_file():
            raise FileNotFoundError(f"не найден обязательный файл {path.name}")
    count = _check_clash(yaml_path, minimum=10)
    uris = [line for line in txt_path.read_text("utf-8").splitlines() if "://" in line]
    if len(uris) < 10 or len(uris) != count:
        raise ValueError(f"whitelist: URI={len(uris)}, YAML={count}")
    meta = json.loads(meta_path.read_text("utf-8"))
    if meta.get("unique_servers") != count:
        raise ValueError(f"whitelist: meta unique_servers={meta.get('unique_servers')} != YAML={count}")
    if "mihomo" not in str(meta.get("verifier", "")).lower():
        raise ValueError(f"whitelist: verifier не mihomo: {meta.get('verifier')!r}")
    return [f"{yaml_path.name}: {count} прокси", f"{txt_path.name}: {len(uris)} URI"]


def _subscription_minimum(path: Path) -> int:
    """Fail closed when a runner/network outage produces a tiny subscription."""
    return {
        "NetherLink-Clash.yaml": 50,
        "NetherLink-100.yaml": 30,
        "NetherLink-50.yaml": 20,
    }.get(path.name, 1)


def _check_subscription() -> list[str]:
    yaml_files = sorted(
        path for path in ROOT.glob("NetherLink*.yaml")
        if path.name not in {"NetherLink.yaml", "NetherLink-WhiteList.yaml"}
    )
    json_files = sorted(ROOT.glob("NetherLink*.json"))
    if not yaml_files:
        raise FileNotFoundError("не найден ни один опубликованный NetherLink*.yaml")
    results = [
        f"{path.name}: {_check_clash(path, minimum=_subscription_minimum(path))} прокси"
        for path in yaml_files
    ]
    for path in json_files:
        _check_json(path)
        results.append(f"{path.name}: JSON OK")
    status_path = ROOT / "status.json"
    if status_path.is_file():
        status = json.loads(status_path.read_text("utf-8"))
        for key, expected in (("main", "NetherLink-Clash.yaml"), ("top100", "NetherLink-100.yaml"), ("top50", "NetherLink-50.yaml")):
            if key in status:
                artifact = ROOT / expected
                if artifact.is_file():
                    actual = yaml.safe_load(artifact.read_text("utf-8"))
                    declared = status[key].get("count")
                    if declared != len(actual.get("proxies", [])):
                        raise ValueError(f"status: {key}.count={declared} != {expected}={len(actual.get('proxies', []))}")
        results.append("status.json: counts match YAML")
    for path in sorted(ROOT.glob("NetherLink-Xray*.txt")):
        lines = [line for line in path.read_text("utf-8").splitlines() if "://" in line]
        if not lines:
            raise ValueError(f"{path.name}: пустая Xray-подписка")
        results.append(f"{path.name}: {len(lines)} URI")
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--whitelist", action="store_true")
    args = parser.parse_args()
    try:
        results = _check_whitelist() if args.whitelist else _check_subscription()
    except Exception as exc:
        print(f"[validate] FAIL: {exc}", file=sys.stderr)
        return 1
    print("[validate] OK")
    for result in results:
        print(f"  - {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
