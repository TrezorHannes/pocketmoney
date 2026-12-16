from __future__ import annotations

import inspect
import zoneinfo
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, List, Optional

import httpx
from lnbits.core.crud import get_wallet
from lnbits.core.models.lnurl import CreateLnurlPayment
from lnbits.core.services import create_invoice, pay_invoice
from lnbits.core.services.lnurl import fetch_lnurl_pay_request
from lnbits.core.services.lnurl import handle as lnurl_handle
from lnbits.settings import settings as lnbits_settings
from lnbits.utils.exchange_rates import fiat_amount_as_satoshis
from lnurl import LnurlErrorResponse, LnurlPayResponse
from lnurl.exceptions import LnurlResponseException
from loguru import logger

try:
    from lnbits.core.crud import get_account, update_account
    from lnbits.core.models.users import UserLabel
except ImportError:  # pragma: no cover - older LNbits < 1.4 fallback
    get_account = None  # type: ignore[assignment]
    update_account = None  # type: ignore[assignment]
    UserLabel = None  # type: ignore[assignment]

from .crud import (
    claim_plan_running,
    create_execution,
    get_items_for_plan,
    get_plan,
    get_settings,
    release_plan_running,
    update_plan_execution,
)
from .models import (
    Execution,
    ExecutionStatus,
    Item,
    SimulateItemResult,
    SimulatePlanResponse,
    TriggerType,
    WalletVerifyResponse,
)

# ---------------------------------------------------------------------------
# Cron & Recurrence Calculation (Zero-Dependency)
# ---------------------------------------------------------------------------

def _parse_cron_field(field: str, min_val: int, max_val: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if "/" in part:
            sub, step_str = part.split("/", 1)
            step = max(1, int(step_str))
            if sub == "*":
                start, end = min_val, max_val
            elif "-" in sub:
                start_str, end_str = sub.split("-", 1)
                start, end = int(start_str), int(end_str)
            else:
                start, end = int(sub), max_val
            for v in range(start, end + 1, step):
                values.add(v)
        elif "-" in part:
            start_str, end_str = part.split("-", 1)
            for v in range(int(start_str), int(end_str) + 1):
                values.add(v)
        elif part == "*":
            for v in range(min_val, max_val + 1):
                values.add(v)
        else:
            values.add(int(part))
    return values


def calculate_next_run(
    cron_expression: str,
    tz_name: str = "UTC",
    from_time: Optional[datetime] = None,
) -> datetime:
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc

    now = from_time or datetime.now(timezone.utc)
    now_local = now.astimezone(tz)

    parts = cron_expression.strip().split()
    if len(parts) != 5:
        # Fallback to weekly Friday 09:00 if invalid
        parts = ["0", "9", "*", "*", "5"]

    mins = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    days = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)

    # In standard cron: 0=Sun, 1=Mon, ..., 5=Fri, 6=Sat, 7=Sun
    # Map to Python weekday (0=Mon ... 6=Sun)
    cron_weekdays = _parse_cron_field(parts[4], 0, 7)
    py_weekdays: set[int] = set()
    for d in cron_weekdays:
        if d == 0 or d == 7:
            py_weekdays.add(6)  # Sunday
        else:
            py_weekdays.add(d - 1)

    cur = now_local.replace(second=0, microsecond=0) + timedelta(minutes=1)

    # Search up to 366 days ahead
    for _ in range(60 * 24 * 366):
        if (
            cur.month in months
            and cur.day in days
            and cur.weekday() in py_weekdays
            and cur.hour in hours
            and cur.minute in mins
        ):
            return cur.astimezone(timezone.utc)
        cur += timedelta(minutes=1)

    # Fallback to 7 days ahead
    return (now + timedelta(days=7)).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Currency Conversion
# ---------------------------------------------------------------------------

async def amount_to_satoshis(amount: Decimal, currency: str) -> int:
    curr = currency.upper().strip()
    if curr in {"SAT", "SATS", "SATOSHI", "SATOSHIS"}:
        return int(amount)

    try:
        sats = await fiat_amount_as_satoshis(float(amount), curr)
        return max(1, int(sats))
    except Exception as exc:
        logger.error(f"Error converting {amount} {curr} to sats: {exc}")
        raise ValueError(f"Could not convert {amount} {curr} to satoshis: {exc}") from exc


# ---------------------------------------------------------------------------
# Accounting Memo Formatting & LNURL Resolution
# ---------------------------------------------------------------------------

# BOLT11 `d` (description) tag encodes length in two 5-bit words (`1023 * 5 // 8` = 639 bytes).
# LNbits' `memo[:640]` slices 640 characters, which overflows FakeWallet/LND at 640 ASCII chars
# or >=160 4-byte UTF-8 emojis. Capping at 639 UTF-8 bytes prevents BOLT11 encoding crashes.
BOLT11_MAX_MEMO_BYTES = 639

_CREATE_INVOICE_SUPPORTS_LABELS = "labels" in inspect.signature(create_invoice).parameters
_PAY_INVOICE_SUPPORTS_LABELS = "labels" in inspect.signature(pay_invoice).parameters

LABEL_COLOR_PALETTE = (
    "#1976d2",
    "#26a69a",
    "#7e57c2",
    "#ef6c00",
    "#ec407a",
    "#43a047",
    "#00897b",
    "#5c6bc0",
    "#8d6e63",
    "#0288d1",
)


def default_label_color(name: str) -> str:
    digest = sum(ord(ch) * (idx + 1) for idx, ch in enumerate(name))
    return LABEL_COLOR_PALETTE[digest % len(LABEL_COLOR_PALETTE)]


async def ensure_account_labels(
    user_id: str,
    labels: List[str],
) -> list[dict[str, Any]]:
    """
    Ensure every label in `labels` exists on `account.extra.labels` as a `UserLabel`
    so LNbits' Wallet UI (`lnbits-payment-list.vue`) renders colored label badges.
    Preserves any existing label colors and descriptions untouched.
    """
    if not labels or not user_id:
        return []
    if get_account is None or UserLabel is None or update_account is None:
        return []

    account = await get_account(user_id)
    if not account or not hasattr(account, "extra") or not hasattr(account.extra, "labels"):
        return []

    existing_names = {lbl.name for lbl in account.extra.labels}
    updated = False
    for raw_name in labels:
        name = (raw_name or "").strip()
        if not name or name in existing_names:
            continue
        account.extra.labels.append(
            UserLabel(name=name, color=default_label_color(name))
        )
        existing_names.add(name)
        updated = True

    if updated:
        await update_account(account)

    return [
        {
            "name": lbl.name,
            "color": lbl.color,
            "description": lbl.description,
        }
        for lbl in account.extra.labels
    ]


def _sanitize_memo_part(value: str) -> str:
    """Collapse control characters, newlines, and tabs into single spaces for CSV safety."""
    if not value:
        return ""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value)
    return " ".join(cleaned.split())


def _utf8_truncate(text: str, max_chars: int, max_utf8_bytes: int) -> str:
    """Truncate `text` to fit both `max_chars` and `max_utf8_bytes` without splitting code points."""
    if max_chars <= 0 or max_utf8_bytes <= 0 or not text:
        return ""
    sliced = text[:max_chars]
    encoded = sliced.encode("utf-8")
    if len(encoded) <= max_utf8_bytes:
        return sliced
    return encoded[:max_utf8_bytes].decode("utf-8", errors="ignore").rstrip()


def _fits_budget(text: str, max_chars: int, max_utf8_bytes: int) -> bool:
    return len(text) <= max_chars and len(text.encode("utf-8")) <= max_utf8_bytes


def build_payment_memo(
    plan_name: str,
    label: str,
    destination: str = "",
    *,
    include_destination: bool = True,
    custom_memo: str = "",
    include_prefix: bool = False,
    max_chars: int = BOLT11_MAX_MEMO_BYTES,
    max_utf8_bytes: int = BOLT11_MAX_MEMO_BYTES,
) -> str:
    """
    Build a human-readable accounting memo from `plan_name`, `label`, and `destination`
    with progressive 5-tier fallback so character and UTF-8 byte limits are never exceeded.
    """
    if max_chars <= 0 or max_utf8_bytes <= 0:
        return ""

    clean_custom = _sanitize_memo_part(custom_memo)
    if clean_custom:
        return _utf8_truncate(clean_custom, max_chars, max_utf8_bytes)

    clean_plan = _sanitize_memo_part(plan_name)
    clean_label = _sanitize_memo_part(label)
    clean_dest = _sanitize_memo_part(destination)

    show_dest = bool(
        include_destination
        and clean_dest
        and clean_dest.lower() != clean_label.lower()
    )
    tier1_dest = (
        f"{clean_dest[:12]}...{clean_dest[-6:]}"
        if len(clean_dest) > 48
        else clean_dest
    )
    tier2_dest = (
        f"{clean_dest[:10]}...{clean_dest[-6:]}"
        if len(clean_dest) > 19
        else clean_dest
    )

    base_pair = (
        f"{clean_plan} -> {clean_label}"
        if clean_plan and clean_label
        else (clean_plan or clean_label)
    )

    candidates: list[str] = []
    if show_dest and base_pair:
        if include_prefix:
            candidates.append(f"PocketMoney: {base_pair} ({tier1_dest})")
            if tier2_dest != tier1_dest:
                candidates.append(f"PocketMoney: {base_pair} ({tier2_dest})")
        candidates.append(f"{base_pair} ({tier1_dest})")
        if tier2_dest != tier1_dest:
            candidates.append(f"{base_pair} ({tier2_dest})")

    if base_pair:
        if include_prefix:
            candidates.append(f"PocketMoney: {base_pair}")
        candidates.append(base_pair)

    for candidate in candidates:
        if _fits_budget(candidate, max_chars, max_utf8_bytes):
            return candidate

    # Tier 5: Shrink plan_name first while keeping recipient label intact so
    # multiple batch payouts executed at the same timestamp stay distinguishable.
    if clean_plan and clean_label:
        suffix = f"... -> {clean_label}"
        rem_chars = max_chars - len(suffix)
        rem_bytes = max_utf8_bytes - len(suffix.encode("utf-8"))
        if rem_chars >= 1 and rem_bytes >= 1:
            short_plan = _utf8_truncate(clean_plan, rem_chars, rem_bytes)
            if short_plan:
                return f"{short_plan}{suffix}"

    if clean_label:
        return _utf8_truncate(clean_label, max_chars, max_utf8_bytes)
    return _utf8_truncate(clean_plan, max_chars, max_utf8_bytes)


def _build_sender_extra(
    plan_id: str,
    plan_name: str,
    item: Item,
    target: str,
    *,
    comment: Optional[str] = None,
    success_action: Optional[str] = None,
) -> dict[str, Any]:
    extra: dict[str, Any] = {
        "tag": "pocketmoney",
        "app": "PocketMoney",
        "plan_id": plan_id,
        "plan_name": plan_name,
        "recipient_label": item.label,
        "destination": target,
    }
    curr = (item.currency or "SAT").upper().strip()
    if curr not in {"SAT", "SATS", "SATOSHI", "SATOSHIS"}:
        extra["fiat_currency"] = curr
        extra["fiat_amount"] = float(item.amount)
    if comment:
        extra["comment"] = comment
    if success_action:
        extra["success_action"] = success_action
    return extra


async def _resolve_lnurl_payment(
    target: str,
    amount_msat: int,
    plan_name: str,
    label: str,
    custom_memo: str = "",
) -> tuple[str, Optional[str], Optional[str]]:
    """
    Resolve an external Lightning Address or LNURL-pay endpoint in two steps:
    1. Fetch pay metadata (`lnurl_handle`) to inspect `res.commentAllowed`.
    2. Fit `comment` to `res.commentAllowed` (or omit when 0/None) and request
       the BOLT11 invoice, retrying once with `comment=None` if a non-compliant
       remote server rejects the comment parameter.
    """
    lookup = (
        target.lower()
        if "@" in target and not target.lower().startswith("lnurl")
        else target
    )
    res = await lnurl_handle(lookup, user_agent=lnbits_settings.user_agent, timeout=10)
    if isinstance(res, LnurlErrorResponse):
        raise LnurlResponseException(res.reason)
    if not isinstance(res, LnurlPayResponse):
        raise LnurlResponseException(
            "Invalid LNURL response. Expected LnurlPayResponse."
        )

    comment_allowed = int(res.commentAllowed or 0)
    lnurl_comment: Optional[str] = None
    if comment_allowed > 0:
        fitted = build_payment_memo(
            plan_name,
            label,
            target,
            include_destination=True,
            custom_memo=custom_memo,
            include_prefix=True,
            max_chars=comment_allowed,
            max_utf8_bytes=BOLT11_MAX_MEMO_BYTES,
        )
        lnurl_comment = fitted or None

    req_data = CreateLnurlPayment(
        res=res,
        amount=amount_msat,
        comment=lnurl_comment,
    )
    try:
        _, action_res = await fetch_lnurl_pay_request(req_data)
    except LnurlResponseException as exc:
        if lnurl_comment is None:
            raise
        logger.warning(
            f"LNURL callback rejected comment for {target} ({exc}); retrying without comment."
        )
        lnurl_comment = None
        req_data_retry = CreateLnurlPayment(
            res=res,
            amount=amount_msat,
            comment=None,
        )
        _, action_res = await fetch_lnurl_pay_request(req_data_retry)

    success_action_json: Optional[str] = None
    if getattr(action_res, "successAction", None):
        sa = action_res.successAction
        success_action_json = (
            sa.model_dump_json() if hasattr(sa, "model_dump_json") else sa.json()
        )

    return str(action_res.pr), lnurl_comment, success_action_json


# ---------------------------------------------------------------------------
# Telegram Notifications
# ---------------------------------------------------------------------------

async def send_telegram_alert(
    bot_token: Optional[str],
    chat_id: Optional[str],
    message: str,
) -> tuple[bool, str]:
    """Send a Telegram message. Returns (success, error_detail).

    error_detail is an empty string on success, or the Telegram API error
    description on failure (e.g. "Unauthorized", "chat not found").
    """
    if not bot_token or not chat_id:
        return False, "Bot token or chat ID is missing."

    clean_token = str(bot_token).strip()
    clean_chat = str(chat_id).strip()

    try:
        url = f"https://api.telegram.org/bot{clean_token}/sendMessage"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                json={"chat_id": clean_chat, "text": message, "parse_mode": "HTML"},
            )
            if resp.status_code == 200:
                return True, ""
            # Telegram API error: extract human-readable description
            try:
                body = resp.json()
                detail = body.get("description", resp.text)
            except Exception:
                detail = resp.text or f"HTTP {resp.status_code}"
            logger.warning(f"Telegram API error ({resp.status_code}): {detail}")
            return False, detail
    except Exception as exc:
        logger.warning(f"Failed to dispatch Telegram message: {exc}")
        return False, str(exc)



# ---------------------------------------------------------------------------
# Privacy-Preserving Target Wallet Verification
# ---------------------------------------------------------------------------

async def verify_target_wallet(
    target_wallet_id: str,
    source_wallet_id: str,
    source_user_id: Optional[str] = None,
) -> WalletVerifyResponse:
    """
    Verify whether `target_wallet_id` exists on this LNbits instance and can
    receive internal transfers from `source_wallet_id`.

    Strictly privacy-preserving: never exposes another user's wallet name,
    balance, user ID, or keys.
    """
    clean_target = (target_wallet_id or "").strip()
    if not clean_target:
        return WalletVerifyResponse(
            valid=False,
            exists=False,
            is_self=False,
            is_same_user=False,
            reason="Wallet ID is required.",
        )

    if clean_target == source_wallet_id:
        return WalletVerifyResponse(
            valid=False,
            exists=True,
            is_self=True,
            is_same_user=True,
            reason="Target wallet cannot be the same as the funding wallet.",
        )

    dest_wallet = await get_wallet(clean_target)
    if not dest_wallet:
        return WalletVerifyResponse(
            valid=False,
            exists=False,
            is_self=False,
            is_same_user=False,
            reason="Wallet ID not found on this LNbits instance.",
        )

    if not getattr(dest_wallet, "can_receive_payments", True):
        return WalletVerifyResponse(
            valid=False,
            exists=True,
            is_self=False,
            is_same_user=bool(source_user_id and dest_wallet.user == source_user_id),
            reason="Target wallet cannot receive payments.",
        )

    is_same_user = bool(source_user_id and dest_wallet.user == source_user_id)
    return WalletVerifyResponse(
        valid=True,
        exists=True,
        is_self=False,
        is_same_user=is_same_user,
        reason=None,
    )


# ---------------------------------------------------------------------------
# Simulation / Dry Run
# ---------------------------------------------------------------------------

async def simulate_plan(plan_id: str, wallet_id: str) -> SimulatePlanResponse:
    plan = await get_plan(plan_id, wallet_id)
    if not plan:
        raise ValueError("Plan not found")

    wallet = await get_wallet(wallet_id)
    if not wallet:
        raise ValueError("Source wallet not found")

    current_balance_sats = wallet.balance_msat // 1000
    items = await get_items_for_plan(plan.id)

    sim_items: List[SimulateItemResult] = []
    total_sats = 0
    warnings: List[str] = []

    for item in items:
        valid = True
        warning = None
        sats = 0
        try:
            sats = await amount_to_satoshis(item.amount, item.currency)
            total_sats += sats

            if item.max_sat_limit and sats > item.max_sat_limit:
                warning = f"Exceeds max sat limit ({sats} > {item.max_sat_limit} sats)"
                valid = False
                warnings.append(f"{item.label}: {warning}")

            # Check recipient validity
            target = item.recipient.strip()
            if target == wallet_id:
                warning = "Recipient cannot be the same as the funding wallet"
                valid = False
                warnings.append(f"{item.label}: {warning}")
            else:
                dest_wallet = await get_wallet(target)
                if not dest_wallet and not ("@" in target or target.lower().startswith("lnurl")):
                    warning = "Recipient is not an internal wallet or valid Lightning Address"
                    valid = False
                    warnings.append(f"{item.label}: {warning}")

        except Exception as e:
            valid = False
            warning = str(e)
            warnings.append(f"{item.label}: {warning}")

        sim_items.append(
            SimulateItemResult(
                label=item.label,
                recipient=item.recipient,
                recipient_type=item.recipient_type,
                amount=item.amount,
                currency=item.currency,
                estimated_sats=sats,
                valid=valid,
                warning=warning,
            )
        )

    if plan.max_sat_limit and total_sats > plan.max_sat_limit:
        warnings.append(
            f"Plan total ({total_sats} sats) exceeds plan budget ceiling ({plan.max_sat_limit} sats)"
        )

    balance_after = current_balance_sats - total_sats
    if balance_after < 0:
        warnings.append(
            f"Insufficient wallet balance! Needed: {total_sats} sats, Available: {current_balance_sats} sats"
        )

    can_execute = len(warnings) == 0 and all(i.valid for i in sim_items)

    return SimulatePlanResponse(
        can_execute=can_execute,
        total_sats=total_sats,
        current_balance_sats=current_balance_sats,
        balance_after_sats=balance_after,
        items=sim_items,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Core Execution Engine
# ---------------------------------------------------------------------------

async def execute_plan(
    plan_id: str,
    triggered_by: str = TriggerType.DAEMON.value,
) -> Execution | None:
    # Atomic DB claim: covers same-process and multi-worker concurrency.
    claimed = await claim_plan_running(plan_id)
    if not claimed:
        if triggered_by == TriggerType.DAEMON.value:
            logger.debug(f"Plan {plan_id} is already running; skipping daemon poll.")
            return None

        plan = await get_plan(plan_id)
        logger.warning(f"Plan {plan_id} is already running, skipping.")
        return await create_execution(
            wallet_id=plan.wallet_id if plan else "unknown",
            plan_id=plan_id,
            triggered_by=triggered_by,
            status=ExecutionStatus.FAILED.value,
            total_sats=0,
            total_fees_msat=0,
            details=[],
            error_message="Plan is already running in another worker.",
        )

    try:
        return await _execute_plan_inner(plan_id, triggered_by)
    finally:
        await release_plan_running(plan_id)


async def _execute_plan_inner(
    plan_id: str,
    triggered_by: str,
) -> Execution | None:
    """
    Core execution logic for a plan. Called by execute_plan inside the
    DB is_running claim guard.
    """
    plan = await get_plan(plan_id)
    if not plan:
        raise ValueError(f"Plan {plan_id} not found")

    if triggered_by == TriggerType.DAEMON.value:
        if not plan.is_active:
            logger.info(
                f"Plan {plan.name} ({plan_id}) is paused; skipping daemon execution."
            )
            return None
        next_run_at = (
            plan.next_run_at.replace(tzinfo=timezone.utc)
            if plan.next_run_at.tzinfo is None
            else plan.next_run_at
        )
        if next_run_at > datetime.now(timezone.utc):
            logger.info(
                f"Plan {plan.name} ({plan_id}) is not due until {next_run_at.isoformat()}; "
                "skipping daemon execution."
            )
            return None

    wallet = await get_wallet(plan.wallet_id)
    if not wallet:
        raise ValueError(f"Funding wallet {plan.wallet_id} not found")

    current_balance_sats = wallet.balance_msat // 1000
    settings = await get_settings(plan.wallet_id)
    bot_token = settings.telegram_bot_token
    chat_id = plan.telegram_chat_id or settings.telegram_chat_id

    items = await get_items_for_plan(plan.id)
    if not items:
        logger.info(f"Plan {plan.name} ({plan_id}) has no line items.")
        next_run = calculate_next_run(plan.cron_expression, plan.timezone)
        await update_plan_execution(plan.id, datetime.now(timezone.utc), next_run)
        return await create_execution(
            wallet_id=plan.wallet_id,
            plan_id=plan.id,
            triggered_by=triggered_by,
            status=ExecutionStatus.SUCCESS.value,
            total_sats=0,
            total_fees_msat=0,
            details=[],
            error_message="No line items in plan.",
        )

    # Daemon and webhook runs consume the current cycle, so skipped/failed runs
    # must still move next_run_at forward. Manual runs leave it untouched so the
    # user can fix the cause (balance, conversion) and retry.
    async def _advance_if_scheduled():
        if triggered_by in (TriggerType.DAEMON.value, TriggerType.WEBHOOK.value):
            now_utc = datetime.now(timezone.utc)
            next_run = calculate_next_run(plan.cron_expression, plan.timezone)
            await update_plan_execution(plan.id, now_utc, next_run)

    # Stage 1: Pre-calculate satoshi costs and verify safety limits
    item_conversions: list[tuple[Item, int]] = []
    total_sats_needed = 0

    for item in items:
        try:
            sats = await amount_to_satoshis(item.amount, item.currency)
            if item.max_sat_limit and sats > item.max_sat_limit:
                err = f"Item {item.label} calculated {sats} sats, exceeding limit of {item.max_sat_limit}"
                logger.warning(err)
                if settings.notify_on_failure:
                    await send_telegram_alert(bot_token, chat_id, f"⚠️ <b>PocketMoney Skipped:</b> {err}")
                await _advance_if_scheduled()
                return await create_execution(
                    wallet_id=plan.wallet_id,
                    plan_id=plan.id,
                    triggered_by=triggered_by,
                    status=ExecutionStatus.SKIPPED_SLIPPAGE.value,
                    total_sats=0,
                    total_fees_msat=0,
                    details=[],
                    error_message=err,
                )
            item_conversions.append((item, sats))
            total_sats_needed += sats
        except Exception as e:
            err = f"Conversion error for {item.label}: {e}"
            logger.error(err)
            if settings.notify_on_failure:
                await send_telegram_alert(bot_token, chat_id, f"❌ <b>PocketMoney Failed:</b> {err}")
            await _advance_if_scheduled()
            return await create_execution(
                wallet_id=plan.wallet_id,
                plan_id=plan.id,
                triggered_by=triggered_by,
                status=ExecutionStatus.FAILED.value,
                total_sats=0,
                total_fees_msat=0,
                details=[],
                error_message=err,
            )

    if plan.max_sat_limit and total_sats_needed > plan.max_sat_limit:
        err = f"Plan total {total_sats_needed} sats exceeds plan ceiling {plan.max_sat_limit}"
        logger.warning(err)
        if settings.notify_on_failure:
            await send_telegram_alert(bot_token, chat_id, f"⚠️ <b>PocketMoney Skipped:</b> {err}")
        await _advance_if_scheduled()
        return await create_execution(
            wallet_id=plan.wallet_id,
            plan_id=plan.id,
            triggered_by=triggered_by,
            status=ExecutionStatus.SKIPPED_SLIPPAGE.value,
            total_sats=0,
            total_fees_msat=0,
            details=[],
            error_message=err,
        )

    # Stage 2: Verify balance sufficiency (Fail-Closed / All-or-Nothing)
    if current_balance_sats < total_sats_needed:
        err = (
            f"Insufficient balance in wallet! Needed: {total_sats_needed} sats, "
            f"Available: {current_balance_sats} sats."
        )
        logger.warning(f"Plan {plan.name} skipped: {err}")
        if settings.notify_on_low_balance or settings.notify_on_failure:
            await send_telegram_alert(
                bot_token,
                chat_id,
                f"⚠️ <b>PocketMoney Low Balance:</b> {err} (Plan: {plan.name})",
            )
        await _advance_if_scheduled()
        return await create_execution(
            wallet_id=plan.wallet_id,
            plan_id=plan.id,
            triggered_by=triggered_by,
            status=ExecutionStatus.SKIPPED_INSUFFICIENT_FUNDS.value,
            total_sats=0,
            total_fees_msat=0,
            details=[],
            error_message=err,
        )

    # Stage 3: Execute payments
    plan_labels = list(plan.labels or [])
    if plan_labels and wallet.user:
        try:
            await ensure_account_labels(wallet.user, plan_labels)
        except Exception as label_err:
            logger.warning(f"Could not sync plan labels to user account: {label_err}")

    details: list[dict[str, Any]] = []
    total_spent_sats = 0
    total_fees_msat = 0
    succeeded_labels: list[str] = []
    failed_labels: list[str] = []
    first_error: Optional[str] = None

    telegram_lines: list[str] = [
        f"💶 🤑 <b>PocketMoney Executed:</b> {plan.name}",
        f"<b>Source Wallet:</b> {wallet.name}",
    ]

    for item, sats in item_conversions:
        target = item.recipient.strip()
        item_detail: dict[str, Any] = {
            "item_id": item.id,
            "label": item.label,
            "recipient": item.recipient,
            "memo": "",
            "amount_fiat": float(item.amount),
            "currency": item.currency,
            "amount_sats": sats,
            "fee_msat": 0,
            "payment_hash": None,
            "status": "pending",
            "error": None,
        }

        try:
            if target == plan.wallet_id:
                raise ValueError("Cannot send internal payment to the same funding wallet")

            # Check if target is an internal wallet
            dest_wallet = await get_wallet(target)
            if dest_wallet:
                is_same_user = dest_wallet.user == wallet.user
                receiver_memo = build_payment_memo(
                    plan.name,
                    item.label,
                    target,
                    include_destination=False,
                    custom_memo=item.memo,
                    include_prefix=False,
                )
                sender_memo = (
                    receiver_memo
                    if is_same_user
                    else build_payment_memo(
                        plan.name,
                        item.label,
                        target,
                        include_destination=True,
                        custom_memo=item.memo,
                        include_prefix=False,
                    )
                )
                item_detail["memo"] = sender_memo

                receiver_extra = (
                    _build_sender_extra(plan.id, plan.name, item, target)
                    if is_same_user
                    else None
                )
                sender_extra = _build_sender_extra(plan.id, plan.name, item, target)

                # Internal zero-fee instant transfer
                logger.debug(f"Executing internal transfer to {item.label} ({target}) for {sats} sats")
                inv_kwargs: dict[str, Any] = {}
                if _CREATE_INVOICE_SUPPORTS_LABELS and is_same_user and plan_labels:
                    inv_kwargs["labels"] = plan_labels
                inv_res = await create_invoice(
                    wallet_id=target,
                    amount=sats,
                    memo=receiver_memo,
                    extra=receiver_extra,
                    internal=True,
                    **inv_kwargs,
                )
                bolt11 = inv_res.bolt11 if hasattr(inv_res, "bolt11") else inv_res[1]
                pay_kwargs: dict[str, Any] = {}
                if _PAY_INVOICE_SUPPORTS_LABELS and plan_labels:
                    pay_kwargs["labels"] = plan_labels
                payment = await pay_invoice(
                    wallet_id=plan.wallet_id,
                    payment_request=bolt11,
                    description=sender_memo,
                    extra=sender_extra,
                    **pay_kwargs,
                )
                payment_hash = payment.payment_hash if hasattr(payment, "payment_hash") else str(payment)
                fee_msat = getattr(payment, "fee", 0) or 0
                total_fees_msat += fee_msat
                item_detail["status"] = "success"
                item_detail["payment_hash"] = payment_hash
                item_detail["fee_msat"] = fee_msat
                total_spent_sats += sats
                succeeded_labels.append(item.label)
                telegram_lines.append(
                    f"• Transferred <b>{item.amount} {item.currency}</b> ({sats:,} sats) to <b>{item.label}</b> (internal)"
                )
            else:
                # External Lightning Address or LNURL-pay
                sender_memo = build_payment_memo(
                    plan.name,
                    item.label,
                    target,
                    include_destination=True,
                    custom_memo=item.memo,
                    include_prefix=False,
                )
                item_detail["memo"] = sender_memo

                logger.debug(f"Resolving external payment to {item.label} ({target}) for {sats} sats")
                bolt11, lnurl_comment, success_action = await _resolve_lnurl_payment(
                    target=target,
                    amount_msat=sats * 1000,
                    plan_name=plan.name,
                    label=item.label,
                    custom_memo=item.memo,
                )
                sender_extra = _build_sender_extra(
                    plan.id,
                    plan.name,
                    item,
                    target,
                    comment=lnurl_comment,
                    success_action=success_action,
                )
                pay_kwargs = {}
                if _PAY_INVOICE_SUPPORTS_LABELS and plan_labels:
                    pay_kwargs["labels"] = plan_labels
                payment = await pay_invoice(
                    wallet_id=plan.wallet_id,
                    payment_request=bolt11,
                    description=sender_memo,
                    extra=sender_extra,
                    **pay_kwargs,
                )
                payment_hash = payment.payment_hash if hasattr(payment, "payment_hash") else str(payment)
                fee_msat = getattr(payment, "fee", 0) or 0
                total_fees_msat += fee_msat
                item_detail["status"] = "success"
                item_detail["payment_hash"] = payment_hash
                item_detail["fee_msat"] = fee_msat
                total_spent_sats += sats
                succeeded_labels.append(item.label)
                telegram_lines.append(
                    f"• Sent <b>{item.amount} {item.currency}</b> ({sats:,} sats) to <b>{item.label}</b> ({target})"
                )

        except Exception as pay_err:
            logger.error(f"Payment failed for item {item.label} ({target}): {pay_err}")
            item_detail["status"] = "failed"
            item_detail["error"] = str(pay_err)
            failed_labels.append(item.label)
            if not first_error:
                first_error = str(pay_err)
            telegram_lines.append(
                f"• ❌ Failed <b>{item.label}</b>: {pay_err}"
            )

        details.append(item_detail)

    # Stage 4: Determine execution status
    # PARTIAL = some succeeded, some failed — user must NOT blindly re-run all
    # to avoid double-paying recipients that already received funds.
    any_succeeded = len(succeeded_labels) > 0
    any_failed = len(failed_labels) > 0

    if not any_failed:
        exec_status = ExecutionStatus.SUCCESS.value
        error_summary = None
    elif any_succeeded and any_failed:
        exec_status = ExecutionStatus.PARTIAL.value
        error_summary = (
            f"Partial failure: {len(succeeded_labels)}/{len(item_conversions)} paid. "
            f"Succeeded: {', '.join(succeeded_labels)}. "
            f"Failed: {', '.join(failed_labels)}. "
            f"First error: {first_error}. "
            f"⚠️ Check execution details before retrying — do not re-run all recipients."
        )
        logger.warning(f"Plan {plan.name} partially completed: {error_summary}")
    else:
        exec_status = ExecutionStatus.FAILED.value
        error_summary = first_error

    # Stage 5: Post-execution accounting & next run scheduling
    now_utc = datetime.now(timezone.utc)
    next_run = calculate_next_run(plan.cron_expression, plan.timezone)
    await update_plan_execution(plan.id, now_utc, next_run)

    execution = await create_execution(
        wallet_id=plan.wallet_id,
        plan_id=plan.id,
        triggered_by=triggered_by,
        status=exec_status,
        total_sats=total_spent_sats,
        total_fees_msat=total_fees_msat,
        details=details,
        error_message=error_summary,
    )

    # Stage 6: Check low-balance threshold warning after payments
    updated_wallet = await get_wallet(plan.wallet_id)
    if updated_wallet:
        remaining_sats = updated_wallet.balance_msat // 1000
        if plan.low_balance_threshold > 0 and remaining_sats < plan.low_balance_threshold:
            low_msg = (
                f"⚠️ <b>Low Balance Alert:</b> Wallet balance ({remaining_sats:,} sats) "
                f"is below threshold ({plan.low_balance_threshold:,} sats)!"
            )
            telegram_lines.append(f"\n{low_msg}")

    # Send Telegram notification
    should_notify = (
        (exec_status == ExecutionStatus.SUCCESS.value and settings.notify_on_success)
        or (exec_status in (ExecutionStatus.FAILED.value, ExecutionStatus.PARTIAL.value) and settings.notify_on_failure)
    )
    if should_notify:
        await send_telegram_alert(bot_token, chat_id, "\n".join(telegram_lines))

    return execution
