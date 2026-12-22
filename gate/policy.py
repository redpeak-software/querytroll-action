"""Runner-local plan verification and merge decisions."""

import hashlib
import os
import tempfile
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .cost import amount
from .inputs import parse_json, read_json, require
from .sql import ALL_RULES, RULES
from .bigquery import RULES as BQ_RULES

ROOT = Path(__file__).resolve().parent
EXIT = {"PASS": 0, "WARN": 1, "BLOCK": 2}
FREE_NOTE = "Review these changes before merging. Advisory warnings exit 0."
# Signed terms have a fixed expiry. A separate renewal grace
# keeps a required merge check working while the renewed signed license is
# swapped into CI. The env var can only shorten the window, never extend it,
# so it cannot be used to run paid rules past the signed expiry indefinitely.
LICENSE_GRACE_DAYS = 7
GRACE_ENV = "QUERYTROLL_LICENSE_GRACE_DAYS"


# Versioned allowlist shipped with the immutable verifier. Removal revokes trust
# for tagged and untagged files alike. Never derive filenames from claims.
ENTITLEMENT_KEYS = {"kid-1": "entitlement.pem"}
LEGACY_IDS = ("kid-1",)
MAX_KEYS = 4


class RunnerError(ValueError):
    """Fixed, path-free runner diagnostics safe for CI logs."""


def verification_keys(obj, purpose):
    if purpose == "policy":
        return [ROOT / "policy.pem"]
    require(purpose == "entitlement" and 0 < len(ENTITLEMENT_KEYS) <= MAX_KEYS,
            "invalid keyring")
    if "kid" in obj:
        kid = obj["kid"]
        require(isinstance(kid, str) and kid and kid in ENTITLEMENT_KEYS,
                "unknown entitlement key")
        return [ROOT / ENTITLEMENT_KEYS[kid]]
    return [ROOT / name for kid, name in ENTITLEMENT_KEYS.items() if kid in LEGACY_IDS]


def signed(path, purpose):
    # Parse once for routing only. No claims are used until the exact bytes verify.
    payload = path.read_bytes()
    try:
        obj = parse_json(payload)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid signature") from exc
    require(isinstance(obj, dict), "invalid signature")
    signature = Path(str(path) + ".sig")
    require(signature.is_file(), "invalid signature")
    size = signature.stat().st_size
    keys = verification_keys(obj, purpose)
    if purpose == "entitlement" and keys and not any(key.is_file() for key in keys):
        raise RunnerError("Install the trusted Team package with its matching public verifier")
    try:
        valid = any(verify_signature(payload, signature, size, key) for key in keys)
    except OSError as exc:
        raise RunnerError("Install OpenSSL with RSA/SHA-256 support in the system path") from exc
    require(valid, "invalid signature")
    require(obj["kind"] == "querytroll-" + purpose, "wrong document type")
    return obj


def verify_signature(payload, signature, size, public_key):
    # dgst can ignore trailing bytes. A detached RSA signature must occupy
    # exactly one modulus, including when a policy uses a larger issuer key.
    modulus = subprocess.run(
        ["openssl", "rsa", "-pubin", "-in", public_key, "-noout", "-modulus"],
        env={"PATH": os.defpath},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    label, _, digits = modulus.stdout.strip().partition(b"=")
    if (modulus.returncode or label != b"Modulus" or not digits
            or size != (len(digits) + 1) // 2):
        return False
    result = subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            public_key,
            "-signature",
            signature,
        ],
        input=payload,
        env={"PATH": os.defpath},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def timestamp(expiry):
    require(isinstance(expiry, str), "expiry needs a timezone")
    expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
    require(expiry.tzinfo is not None, "expiry needs a timezone")
    return expiry


def active(expiry, now):
    return timestamp(expiry) > now


def grace_days():
    raw = os.getenv(GRACE_ENV, "").strip()
    try:
        days = int(raw) if raw else LICENSE_GRACE_DAYS
    except ValueError:
        days = LICENSE_GRACE_DAYS
    return max(0, min(days, LICENSE_GRACE_DAYS))


def license_state(expiry, now):
    """Return (usable, warning) for a signature-verified entitlement."""
    expiry = timestamp(expiry)
    if expiry > now:
        return True, ""
    days = grace_days()
    if now < expiry + timedelta(days=days):
        return True, (
            f"License expired on {expiry.astimezone(timezone.utc):%Y-%m-%d} — "
            f"{days}-day grace period active; update your renewed license token"
        )
    return False, ""


def check_clock(key, now):
    """Detect rollback on a persistent runner. Ephemeral runners need trusted UTC."""
    root = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state") / "querytroll"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = hashlib.sha256(str(key.get("id", key["issued_at"])).encode()).hexdigest()
    mark = root / name
    previous = timestamp(mark.read_text()) if mark.exists() else None
    if previous:
        require(now + timedelta(minutes=5) >= previous, "runner clock moved backwards")
        if now <= previous:
            return previous
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as tmp:
        tmp.write(now.isoformat())
    os.replace(tmp.name, mark)
    return now


def configure(args):
    args.now = datetime.now(timezone.utc)
    args.simulated = args.plan != "free"
    args.license_warning = ""
    if args.entitlement:
        require(not args.simulated, "choose either entitlement or simulation")
        # Signature first: a tampered or unsigned document never reaches the
        # grace logic and always fails immediately.
        key = signed(args.entitlement, "entitlement")
        issued = timestamp(key["issued_at"])
        expiry = timestamp(key["expires"])
        maximum = 366 if key.get("metadata", {}).get("billing") == "annual" else 31
        require(issued <= args.now + timedelta(minutes=5), "clock before issuance")
        require(issued < expiry <= issued + timedelta(days=maximum), "invalid signed term")
        require(key.get("tier", key["plan"]) == key["plan"], "conflicting tier")
        try:
            args.now = check_clock(key, args.now)
        except (OSError, RuntimeError) as exc:
            raise RunnerError("Set XDG_STATE_HOME to a writable private state directory") from exc
        usable, args.license_warning = license_state(key["expires"], args.now)
        require(usable, "expired entitlement (renewal grace period ended)")
        require(key["plan"] in ("team", "scale"), "unknown entitlement")
        args.plan = key["plan"]
    if args.simulated:
        require(
            not any(os.getenv(k) for k in ("CI", "GITHUB_ACTIONS", "GITHUB_ACTION_PATH")),
            "plan simulation is local only",
        )
        fixtures = Path(__file__).resolve().parents[1] / "examples"
        folder = args.manifest.resolve(strict=True).parent
        require(folder in (fixtures, fixtures / "bigquery-demo"), "simulation requires bundled fixtures")
        allowed = {
            "manifest": folder / "manifest.json",
            "metadata": folder / ("account_usage.json" if folder == fixtures else "metadata.json"),
            "project": folder,
            "base_manifest": folder / "base-manifest.json",
            "table_stats": folder / "table_stats.json",
            "diff": fixtures / "pr.diff",
        }
        for name, expected in allowed.items():
            path = getattr(args, name)
            require(path is None or path.resolve(strict=True) == expected,
                    "simulation requires bundled fixtures")
        args.plan = "free"
    if args.plan == "free":
        require(not args.repo and not args.exceptions, "Team required")
        args.mode = "advisory"
    args.mode = args.mode or "enforce"
    exceptions = read_json(args.exceptions)["exceptions"] if args.exceptions else []
    if args.policy:
        require(args.plan == "scale", "Scale required")
        require(
            not (
                args.exceptions
                or args.monthly_budget is not None
                or args.per_run_budget is not None
            ),
            "shared policy replaces local settings",
        )
        policy = signed(args.policy, "policy")
        require(active(policy["expires"], args.now), "expired policy")
        require(
            set(policy) <= {"kind", "expires", "monthly_budget", "per_run_budget", "exceptions"},
            "unknown policy setting",
        )
        args.monthly_budget = policy.get("monthly_budget")
        args.per_run_budget = policy.get("per_run_budget")
        exceptions = policy.get("exceptions", [])
    require(isinstance(exceptions, list), "expected exception list")
    args.waivers = {}
    for item in exceptions:
        key = (item.get("repo", "main"), item["model"], item["rule"])
        require(key not in args.waivers and item["rule"] in (ALL_RULES | BQ_RULES), "invalid exception")
        args.waivers[key] = (item["expires"], active(item["expires"], args.now))


def decide(args, models, totals, projected):
    budgets = {}
    for key, limit in (("monthly_usd", args.monthly_budget), ("usd_per_run", args.per_run_budget)):
        if limit is not None:
            limit = amount(limit)
            # Known reads can prove an overage. A partial subtotal can never
            # prove compliance, even at an inclusive threshold.
            exceeded = projected[key] > limit
            if not exceeded and totals.get("partial"):
                exceeded = None
            budgets[key] = dict(limit=limit, projected=projected[key], exceeded=exceeded)
    budget_block = any(b["exceeded"] is not False for b in budgets.values())
    enforcement = bool(args.entitlement) and not args.simulated and args.mode == "enforce"
    audit = []
    for m in models:
        head = m["head"]
        if args.plan == "free" and m["base"]:
            m["base"]["findings"] = []
        kept = []
        for finding in head["findings"]:
            waiver = args.waivers.get((m["repo"], m["id"], finding["rule"]))
            if waiver:
                expiry, valid = waiver
                audit.append(
                    dict(
                        at=args.now.isoformat(),
                        repo=m["repo"],
                        model=m["id"],
                        rule=finding["rule"],
                        expires=expiry,
                        applied=valid,
                    )
                )
                if valid:
                    continue
            kept.append(finding)
        head["findings"] = kept
        m["status"] = max((f["level"] for f in kept), key=EXIT.get, default="PASS")
        if budgets and head.get("target_unknown"):
            m["budget_note"] = "Add the incremental destination size to the metadata."
        elif budget_block and len(models) == 1:
            m["budget_note"] = "This model exceeds the configured cost cap."
        if m.get("budget_note") and m["status"] != "BLOCK":
            m["status"] = "BLOCK" if enforcement else "WARN"
    models.sort(key=lambda m: (-EXIT[m["status"]], -m["head"]["monthly_usd"], m["path"]))
    status = max((m["status"] for m in models), key=EXIT.get, default="PASS")
    free = args.plan == "free"
    note = ""
    omitted_note = ""
    if free:
        if status == "BLOCK" or budget_block:
            note = FREE_NOTE
        # Rank across the whole PR before serializing any artifact.
        remaining = 3
        for level in ("BLOCK", "WARN"):
            for m in models:
                for f in m["head"]["findings"]:
                    if f["level"] == level:
                        if remaining:
                            remaining -= 1
                        else:
                            m["hidden"] = True
                            f["hidden"] = True
        for m in models:
            h = m["head"]
            h["findings"] = [f for f in h["findings"] if not f.get("hidden")]
            m["status"] = "WARN" if m["status"] != "PASS" else "PASS"
            for f in h["findings"]:
                f["level"] = "WARN"
        omitted = [m for m in models if m.get("hidden") and not m["head"]["findings"]]
        if omitted:
            has_baseline = all(m["monthly_delta"] is not None for m in omitted)
            if has_baseline:
                omitted_usd = sum(
                    (max(Decimal("0.00"), m["monthly_delta"]) for m in omitted),
                    Decimal("0.00"),
                )
                sign = "+"
            else:
                omitted_usd = sum(
                    (
                        max(Decimal("0.00"), m["monthly_delta"])
                        if m["monthly_delta"] is not None
                        else m["head"]["monthly_usd"]
                        for m in omitted
                    ),
                    Decimal("0.00"),
                )
                sign = ""
            plural = "s" if len(omitted) != 1 else ""
            omitted_note = (
                f"Showing top 3 findings; {len(omitted)} additional model{plural} "
                f"({sign}${omitted_usd:,.2f}/mo) omitted on Free tier"
            )
    if budget_block:
        status = "BLOCK"
    if not enforcement and status == "BLOCK":
        status = "WARN"
    result = dict(
        plan=args.plan,
        mode=args.mode,
        simulated=args.simulated,
        status=status,
        exit_code=EXIT[status] if enforcement else 0,
        note=note,
        budgets=budgets,
        audit=audit,
    )
    if omitted_note:
        result["omitted_note"] = omitted_note
    if getattr(args, "license_warning", ""):
        result["license_warning"] = args.license_warning
    return result
