import json
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
ACCOUNTS_FILE = BASE_DIR / "accounts.json"
HISTORY_FILE = BASE_DIR / "reaction_history.json"


def load_config() -> dict[str, Any]:
    """Load API configuration from config.json."""
    if not CONFIG_FILE.exists():
        return {}
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_config(config: dict[str, Any]) -> None:
    """Save API configuration to config.json."""
    with CONFIG_FILE.open("w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def load_accounts() -> list[dict[str, Any]]:
    """Load saved Telegram accounts and their session tokens from accounts.json."""
    if not ACCOUNTS_FILE.exists():
        return []
    try:
        with ACCOUNTS_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_accounts(accounts: list[dict[str, Any]]) -> None:
    """Save Telegram accounts and their session tokens to accounts.json."""
    with ACCOUNTS_FILE.open("w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)


def upsert_account(account: dict[str, Any]) -> None:
    """Insert or update an account entry by user_id or phone."""
    accounts = load_accounts()
    user_id = account.get("user_id")
    phone = account.get("phone")

    updated = False
    for idx, existing in enumerate(accounts):
        if (user_id is not None and existing.get("user_id") == user_id) or (
            phone and existing.get("phone") == phone
        ):
            accounts[idx] = account
            updated = True
            break

    if not updated:
        accounts.append(account)

    save_accounts(accounts)


def remove_accounts_by_ids(user_ids: set[int]) -> list[dict[str, Any]]:
    """Remove accounts matching given user_ids and return remaining accounts."""
    accounts = load_accounts()
    remaining = [acc for acc in accounts if acc.get("user_id") not in user_ids]
    save_accounts(remaining)
    return remaining


def format_account_label(acc: dict[str, Any]) -> str:
    """Build a readable display label for an account."""
    name = acc.get("first_name") or "Без имени"
    username = f"@{acc['username']}" if acc.get("username") else "без username"
    phone = acc.get("phone") or "—"
    premium = " ⭐Premium" if acc.get("is_premium") else ""
    return f"{name} ({username}, {phone}){premium}"


def export_accounts_to_file(accounts: list[dict[str, Any]], file_path: Path) -> None:
    """Export selected accounts to a JSON file."""
    with file_path.open("w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)


def import_accounts_from_file(file_path: Path) -> tuple[int, int]:
    """
    Import accounts from a JSON file into accounts.json.
    Returns (imported_count, skipped_count).
    """
    with file_path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    if isinstance(raw, dict):
        items = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("Файл должен содержать JSON-список или объект аккаунта.")

    imported = 0
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        session = item.get("session")
        if not isinstance(session, str) or not session.strip():
            skipped += 1
            continue
        account_data = {
            "user_id": item.get("user_id"),
            "phone": item.get("phone") or "",
            "username": item.get("username"),
            "first_name": item.get("first_name") or "",
            "is_premium": bool(item.get("is_premium", False)),
            "session": session.strip(),
        }
        upsert_account(account_data)
        imported += 1

    return imported, skipped


def load_reaction_history() -> list[dict[str, Any]]:
    """Load history of posts where reactions were placed."""
    if not HISTORY_FILE.exists():
        return []
    try:
        with HISTORY_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_reaction_history(history: list[dict[str, Any]]) -> None:
    """Save reaction history to reaction_history.json."""
    with HISTORY_FILE.open("w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def record_reaction(user_id: int, target: str, channel_title: str, msg_id: int) -> None:
    """Record that `user_id` placed a reaction on `(target, msg_id)`."""
    history = load_reaction_history()
    for item in history:
        if (
            item.get("user_id") == user_id
            and item.get("target") == target
            and item.get("msg_id") == msg_id
        ):
            item["channel_title"] = channel_title
            save_reaction_history(history)
            return

    history.append(
        {
            "user_id": user_id,
            "target": target,
            "channel_title": channel_title,
            "msg_id": msg_id,
        }
    )
    save_reaction_history(history)


def remove_reaction_records(records: list[dict[str, Any]]) -> None:
    """Remove specified `(user_id, target, msg_id)` entries from reaction_history.json."""
    if not records:
        return
    to_remove = {
        (r.get("user_id"), r.get("target"), r.get("msg_id"))
        for r in records
    }
    history = load_reaction_history()
    remaining = [
        item
        for item in history
        if (item.get("user_id"), item.get("target"), item.get("msg_id")) not in to_remove
    ]
    save_reaction_history(remaining)
