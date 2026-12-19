import asyncio
import random
import re
from typing import Any

import questionary
from rich.console import Console
from telethon import TelegramClient, functions, types
from telethon.errors import (
    AuthKeyUnregisteredError,
    ChannelPrivateError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    PremiumAccountRequiredError,
    ReactionInvalidError,
    ReactionsTooManyError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

from config import (
    format_account_label,
    load_accounts,
    record_reaction,
    remove_accounts_by_ids,
    remove_reaction_records,
    upsert_account,
)

FALLBACK_STANDARD_REACTIONS = [
    "👍", "❤️", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "🎉", "🤩",
    "🙏", "👌", "🕊", "😍", "🐳", "❤️‍🔥", "💯", "🤣", "⚡", "🏆",
    "🤨", "😐", "🍓", "🍾", "😈", "😴", "🤓", "👻", "👀", "🙈",
    "😇", "🤝", "✍️", "🤗", "🫡", "🤪", "🗿", "🆒", "💘", "🦄",
    "😘", "😎", "👾", "🤷", "💔", "😭", "😢",
]

NEGATIVE_EMOJIS = {
    "👎", "🤬", "🤮", "💩", "🤡", "🖕", "😡", "🤢", "😒",
    "🙄", "😤", "😠", "💀", "☠️", "😨", "😱",
}

DEFAULT_MAX_REACTIONS_PER_POST = 11

REACTION_CATEGORIES: dict[str, tuple[str, set[str]]] = {
    "support": (
        "🔥 Одобрение и огонь",
        {"👍", "🔥", "👏", "💯", "🏆", "⚡", "🎉", "🤩", "👌", "🤝", "🫡", "🆒"},
    ),
    "love": (
        "❤️ Любовь и теплота",
        {"❤️", "🥰", "😍", "❤️‍🔥", "💘", "😘", "💋", "🤗", "🕊"},
    ),
    "funny": (
        "😂 Смех и веселье",
        {"😁", "🤣", "🤪", "🦄", "🍾", "🍓", "👾", "😎", "👻", "🙈"},
    ),
    "thinking": (
        "🤔 Нейтральные и задумчивость",
        {"🤔", "🤯", "🤨", "😐", "👀", "🤓", "✍️", "😴", "😴", "🗿", "🤷", "😈"},
    ),
    "sad": (
        "😢 Грусть и сочувствие",
        {"💔", "😭", "😢", "🙏"},
    ),
}


def normalize_channel_link(raw_link: str) -> str:
    """Normalize a Telegram channel link or username into a form Telethon accepts."""
    link = raw_link.strip()
    if not link:
        return ""
    match = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/([^/?#]+)", link, re.IGNORECASE)
    if match:
        slug = match.group(1)
        if slug.startswith("+") or slug.lower() == "joinchat":
            return link
        return slug
    return link


def parse_post_link(raw_link: str) -> tuple[str | types.PeerChannel, int] | None:
    """
    Parse a Telegram post URL into (channel_target, message_id).
    Supports https://t.me/channel/123 and https://t.me/c/1234567890/123.
    """
    link = raw_link.strip()
    private_match = re.match(
        r"^(?:https?://)?(?:t\.me|telegram\.me)/c/(\d+)/(\d+)",
        link,
        re.IGNORECASE,
    )
    if private_match:
        channel_id = int(private_match.group(1))
        msg_id = int(private_match.group(2))
        return types.PeerChannel(channel_id), msg_id

    public_match = re.match(
        r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)/(\d+)",
        link,
        re.IGNORECASE,
    )
    if public_match:
        username = public_match.group(1)
        if username.lower() in {"c", "joinchat"}:
            return None
        msg_id = int(public_match.group(2))
        return username, msg_id

    return None


def _target_to_str(target: str | types.PeerChannel) -> str:
    """Serialize channel target to a string for reaction history storage."""
    if isinstance(target, types.PeerChannel):
        return f"c/{target.channel_id}"
    return str(target)


def _str_to_target(raw: str) -> str | types.PeerChannel:
    """Deserialize channel target from reaction history storage."""
    if raw.startswith("c/") and raw[2:].isdigit():
        return types.PeerChannel(int(raw[2:]))
    return raw


str_to_target = _str_to_target


async def add_account_interactive(api_id: int, api_hash: str, console: Console) -> bool:
    """Walk the user through logging into a Telegram account and save its session token."""
    phone = await questionary.text(
        "Введите номер телефона (в международном формате, например +79991234567):"
    ).ask_async()

    if not phone or not phone.strip():
        console.print("[yellow]Отменено.[/yellow]")
        return False

    phone = phone.strip()
    client = TelegramClient(StringSession(), api_id, api_hash)

    try:
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError:
            console.print("[red]Неверный формат номера телефона.[/red]")
            return False
        except FloodWaitError as e:
            console.print(f"[red]Слишком много попыток. Подождите {e.seconds} сек.[/red]")
            return False

        console.print("[cyan]Код подтверждения отправлен в Telegram (или по SMS).[/cyan]")

        for attempt in range(3):
            code = await questionary.text("Введите код из Telegram:").ask_async()
            if not code or not code.strip():
                console.print("[yellow]Ввод кода отменён.[/yellow]")
                return False

            try:
                await client.sign_in(phone=phone, code=code.strip(), phone_code_hash=sent.phone_code_hash)
                break
            except PhoneCodeInvalidError:
                console.print("[red]Неверный код. Попробуйте ещё раз.[/red]")
                if attempt == 2:
                    return False
            except PhoneCodeExpiredError:
                console.print("[red]Срок действия кода истёк. Попробуйте добавить аккаунт заново.[/red]")
                return False
            except SessionPasswordNeededError:
                console.print("[cyan]На аккаунте включена двухэтапная аутентификация (облачный пароль).[/cyan]")
                for pw_attempt in range(3):
                    password = await questionary.password("Введите облачный пароль:").ask_async()
                    if password is None:
                        console.print("[yellow]Ввод пароля отменён.[/yellow]")
                        return False
                    try:
                        await client.sign_in(password=password)
                        break
                    except PasswordHashInvalidError:
                        console.print("[red]Неверный облачный пароль. Попробуйте ещё раз.[/red]")
                        if pw_attempt == 2:
                            return False
                break

        me = await client.get_me()
        session_str = client.session.save()
        account_data = {
            "user_id": me.id,
            "phone": me.phone or phone,
            "username": me.username,
            "first_name": me.first_name or "",
            "is_premium": bool(getattr(me, "premium", False)),
            "session": session_str,
        }
        upsert_account(account_data)
        console.print(
            f"[green]Аккаунт успешно добавлен и сохранён:[/green] {format_account_label(account_data)}"
        )
        return True
    except Exception as exc:
        console.print(f"[red]Ошибка при добавлении аккаунта: {exc}[/red]")
        return False
    finally:
        await client.disconnect()


async def logout_and_delete_accounts(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    console: Console,
) -> None:
    """Log out from selected Telegram accounts and remove their saved tokens."""
    removed_ids: set[int] = set()

    for acc in selected_accounts:
        label = format_account_label(acc)
        session_str = acc.get("session", "")
        user_id = acc.get("user_id")

        if not session_str:
            if user_id is not None:
                removed_ids.add(user_id)
            console.print(f"[yellow]{label}: токен отсутствует, удалён локально.[/yellow]")
            continue

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        try:
            await client.connect()
            if await client.is_user_authorized():
                await client.log_out()
                console.print(f"[green]{label}: выход выполнен, токен удалён.[/green]")
            else:
                console.print(f"[yellow]{label}: сессия уже неактивна, удалён локально.[/yellow]")
        except AuthKeyUnregisteredError:
            console.print(f"[yellow]{label}: сессия уже завершена на сервере, удалён локально.[/yellow]")
        except Exception as exc:
            console.print(
                f"[yellow]{label}: не удалось завершить сессию на сервере ({exc}), удалён локально.[/yellow]"
            )
        finally:
            await client.disconnect()
            if user_id is not None:
                removed_ids.add(user_id)

    if removed_ids:
        remove_accounts_by_ids(removed_ids)


async def import_account_by_session(
    api_id: int,
    api_hash: str,
    session_str: str,
    console: Console,
) -> bool:
    """Validate a raw Telethon StringSession token, fetch user info, and save it."""
    token = session_str.strip()
    if not token:
        console.print("[yellow]Пустая строка сессии.[/yellow]")
        return False

    client = TelegramClient(StringSession(token), api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            console.print("[red]Токен сессии недействителен или устарел.[/red]")
            return False

        me = await client.get_me()
        account_data = {
            "user_id": me.id,
            "phone": me.phone or "",
            "username": me.username,
            "first_name": me.first_name or "",
            "is_premium": bool(getattr(me, "premium", False)),
            "session": token,
        }
        upsert_account(account_data)
        console.print(
            f"[green]Аккаунт успешно импортирован:[/green] {format_account_label(account_data)}"
        )
        return True
    except Exception as exc:
        console.print(f"[red]Ошибка при проверке StringSession: {exc}[/red]")
        return False
    finally:
        await client.disconnect()


async def _fetch_standard_reactions(client: TelegramClient, allow_premium: bool) -> list[types.TypeReaction]:
    """Fetch Telegram's standard reaction emojis, falling back to a built-in list."""
    try:
        res = await client(functions.messages.GetAvailableReactionsRequest(hash=0))
        if isinstance(res, types.messages.AvailableReactions) and res.reactions:
            reactions: list[types.TypeReaction] = []
            for item in res.reactions:
                if getattr(item, "inactive", False):
                    continue
                if getattr(item, "premium", False) and not allow_premium:
                    continue
                reactions.append(types.ReactionEmoji(emoticon=item.reaction))
            if reactions:
                return reactions
    except Exception:
        pass
    return [types.ReactionEmoji(emoticon=emoji) for emoji in FALLBACK_STANDARD_REACTIONS]


async def _get_channel_reaction_pools(
    client: TelegramClient,
    entity: Any,
    posts: list[types.Message],
) -> tuple[list[types.TypeReaction], list[types.TypeReaction], int]:
    """
    Return (standard_reactions, custom_reactions, reactions_limit) allowed in the channel.
    Paid reactions (ReactionPaid) are excluded.
    """
    standard: list[types.TypeReaction] = []
    custom: list[types.TypeReaction] = []
    reactions_limit = DEFAULT_MAX_REACTIONS_PER_POST

    try:
        full = await client(functions.channels.GetFullChannelRequest(channel=entity))
        avail = getattr(full.full_chat, "available_reactions", None)
        raw_limit = getattr(full.full_chat, "reactions_limit", None)
        if isinstance(raw_limit, int) and raw_limit > 0:
            reactions_limit = raw_limit
    except Exception:
        avail = None

    if isinstance(avail, types.ChatReactionsNone):
        return [], [], reactions_limit

    if isinstance(avail, types.ChatReactionsSome):
        for r in avail.reactions:
            if isinstance(r, types.ReactionEmoji):
                standard.append(r)
            elif isinstance(r, types.ReactionCustomEmoji):
                custom.append(r)
        return standard, custom, reactions_limit

    # ChatReactionsAll or unknown fallback
    allow_custom = isinstance(avail, types.ChatReactionsAll) and bool(getattr(avail, "allow_custom", False))
    standard = await _fetch_standard_reactions(client, allow_premium=allow_custom)

    if allow_custom:
        seen_ids: set[int] = set()
        for post in posts:
            msg_reactions = getattr(post, "reactions", None)
            if not msg_reactions or not getattr(msg_reactions, "results", None):
                continue
            for rc in msg_reactions.results:
                r = getattr(rc, "reaction", None)
                if isinstance(r, types.ReactionCustomEmoji) and r.document_id not in seen_ids:
                    seen_ids.add(r.document_id)
                    custom.append(r)

    return standard, custom, reactions_limit


def reaction_key(reaction: types.TypeReaction) -> tuple[str, Any]:
    """Return a hashable key for comparing Telethon reaction objects."""
    if isinstance(reaction, types.ReactionEmoji):
        return ("emoji", reaction.emoticon)
    if isinstance(reaction, types.ReactionCustomEmoji):
        return ("custom", reaction.document_id)
    return ("other", str(reaction))


_reaction_key = reaction_key


def _get_my_chosen_reactions(post: types.Message) -> list[types.TypeReaction]:
    """Return reactions placed by the currently authorized account on `post`."""
    chosen: list[types.TypeReaction] = []
    msg_reactions = getattr(post, "reactions", None)
    if not msg_reactions or not getattr(msg_reactions, "results", None):
        return chosen
    for rc in msg_reactions.results:
        if getattr(rc, "chosen_order", None) is not None:
            r = getattr(rc, "reaction", None)
            if isinstance(r, (types.ReactionEmoji, types.ReactionCustomEmoji)):
                chosen.append(r)
    return chosen


def _extract_post_reactions(post: types.Message) -> list[types.TypeReaction]:
    """Extract existing non-paid reactions currently placed on a post."""
    existing: list[types.TypeReaction] = []
    seen: set[tuple[str, Any]] = set()
    msg_reactions = getattr(post, "reactions", None)
    if not msg_reactions or not getattr(msg_reactions, "results", None):
        return existing

    for rc in msg_reactions.results:
        r = getattr(rc, "reaction", None)
        if isinstance(r, (types.ReactionEmoji, types.ReactionCustomEmoji)):
            key = _reaction_key(r)
            if key not in seen:
                seen.add(key)
                existing.append(r)
    return existing


def filter_reactions_by_category(
    standard_pool: list[types.TypeReaction],
    custom_pool: list[types.TypeReaction],
    category_key: str,
) -> tuple[list[types.TypeReaction], list[types.TypeReaction]]:
    """Filter reaction pools to match a chosen category."""
    if category_key == "custom":
        return [], list(custom_pool)
    cat_info = REACTION_CATEGORIES.get(category_key)
    if not cat_info:
        return list(standard_pool), list(custom_pool)
    _, allowed_emojis = cat_info
    filtered_std = [
        r
        for r in standard_pool
        if isinstance(r, types.ReactionEmoji) and r.emoticon in allowed_emojis
    ]
    return filtered_std, []


def _filter_positive_reactions(reactions: list[types.TypeReaction]) -> list[types.TypeReaction]:
    """Keep only neutral or positive standard reactions (exclude hate/negative emojis)."""
    filtered = [
        r
        for r in reactions
        if not (isinstance(r, types.ReactionEmoji) and r.emoticon in NEGATIVE_EMOJIS)
    ]
    return filtered


async def _resolve_custom_emoji_alts(
    client: TelegramClient,
    custom_reactions: list[types.TypeReaction],
) -> dict[int, str]:
    """Fetch fallback emoji characters (alt) for custom emoji document IDs."""
    doc_ids = [
        r.document_id
        for r in custom_reactions
        if isinstance(r, types.ReactionCustomEmoji)
    ]
    if not doc_ids:
        return {}
    alts: dict[int, str] = {}
    try:
        docs = await client(functions.messages.GetCustomEmojiDocumentsRequest(document_id=doc_ids))
        for doc in docs:
            alt = ""
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, types.DocumentAttributeCustomEmoji) and getattr(attr, "alt", None):
                    alt = attr.alt
                    break
            if alt:
                alts[doc.id] = alt
    except Exception:
        pass
    return alts


def _format_reaction(reaction: types.TypeReaction, custom_alts: dict[int, str] | None = None) -> str:
    if isinstance(reaction, types.ReactionEmoji):
        return reaction.emoticon
    if isinstance(reaction, types.ReactionCustomEmoji):
        alt = (custom_alts or {}).get(reaction.document_id)
        if alt:
            return f"{alt} (премиум, id:{reaction.document_id})"
        return f"премиум (id:{reaction.document_id})"
    return str(reaction)


async def fetch_channel_reactions_preview(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    target: str | types.PeerChannel,
    console: Console,
    msg_id: int | None = None,
    post_count: int = 5,
) -> tuple[list[types.TypeReaction], list[types.TypeReaction], dict[int, str]]:
    """
    Connect with the first authorized selected account to inspect available reactions
    in `target` (custom/premium first, then positive/neutral standard reactions).
    Returns (custom_pool, positive_standard_pool, custom_alts).
    """
    for acc in selected_accounts:
        session_str = acc.get("session", "")
        if not session_str:
            continue

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                continue

            entity = await client.get_entity(target)
            posts: list[types.Message] = []
            if msg_id is not None:
                msg = await client.get_messages(entity, ids=msg_id)
                if msg and not isinstance(msg, types.MessageService):
                    posts.append(msg)
            else:
                async for msg in client.iter_messages(entity, limit=post_count * 2):
                    if isinstance(msg, types.MessageService):
                        continue
                    posts.append(msg)
                    if len(posts) >= post_count:
                        break

            standard_pool, custom_pool, _ = await _get_channel_reaction_pools(client, entity, posts)
            positive_standard = _filter_positive_reactions(standard_pool)
            custom_alts = await _resolve_custom_emoji_alts(client, custom_pool)
            return custom_pool, positive_standard, custom_alts
        except ChannelPrivateError:
            console.print("[red]Канал приватный или недоступен без подписки.[/red]")
            return [], [], {}
        except Exception as exc:
            console.print(f"[yellow]Не удалось получить список реакций с аккаунта {format_account_label(acc)}: {exc}[/yellow]")
            continue
        finally:
            await client.disconnect()

    return [], [], {}


def _pick_existing_reaction(
    existing_on_post: list[types.TypeReaction],
    custom_pool: list[types.TypeReaction],
    standard_pool: list[types.TypeReaction],
    excluded_keys: set[tuple[str, Any]] | None = None,
) -> types.TypeReaction | None:
    """Pick a reaction already present on the post, preferring our allowed pools."""
    if not existing_on_post:
        return None
    excl = excluded_keys or set()
    allowed_existing = [r for r in existing_on_post if _reaction_key(r) not in excl]
    candidates = allowed_existing if allowed_existing else existing_on_post

    custom_keys = {_reaction_key(r) for r in custom_pool}
    std_keys = {_reaction_key(r) for r in standard_pool}

    in_custom = [r for r in candidates if _reaction_key(r) in custom_keys]
    if in_custom:
        return random.choice(in_custom)

    in_std = [r for r in candidates if _reaction_key(r) in std_keys]
    if in_std:
        return random.choice(in_std)

    non_hate = _filter_positive_reactions(candidates)
    if non_hate:
        return random.choice(non_hate)

    return random.choice(candidates)


async def _send_reaction_for_post(
    client: TelegramClient,
    entity: Any,
    post: types.Message,
    custom_pool: list[types.TypeReaction],
    standard_pool: list[types.TypeReaction],
    reactions_limit: int,
    fixed_reaction: types.TypeReaction | None,
    custom_alts: dict[int, str],
    console: Console,
    excluded_keys: set[tuple[str, Any]] | None = None,
) -> bool:
    """
    Send a reaction to a single post, respecting the channel's `reactions_limit` per post.
    If the post already has `reactions_limit` unique reactions, picks from existing ones.
    """
    post_id = post.id
    existing_on_post = _extract_post_reactions(post)
    at_limit = len(existing_on_post) >= reactions_limit

    if fixed_reaction is not None:
        chosen = fixed_reaction
    elif at_limit:
        chosen = _pick_existing_reaction(existing_on_post, custom_pool, standard_pool, excluded_keys)
        if chosen is None:
            console.print(f"  [red]✗[/red] Пост #{post_id}: достигнут лимит реакций ({reactions_limit}), нет подходящих.")
            return False
    elif custom_pool:
        chosen = random.choice(custom_pool)
    elif standard_pool:
        chosen = random.choice(standard_pool)
    else:
        console.print(f"  [red]✗[/red] Пост #{post_id}: нет доступных реакций.")
        return False

    try:
        await client(
            functions.messages.SendReactionRequest(
                peer=entity,
                msg_id=post_id,
                reaction=[chosen],
            )
        )
        suffix = " (из уже стоящих, лимит поста)" if (fixed_reaction is None and at_limit) else ""
        console.print(
            f"  [green]✓[/green] Пост #{post_id}: поставлена реакция {_format_reaction(chosen, custom_alts)}{suffix}"
        )
        return True
    except ReactionsTooManyError:
        if fixed_reaction is not None:
            console.print(
                f"  [red]✗[/red] Пост #{post_id}: достигнут лимит уникальных реакций ({reactions_limit}), выбранная реакция не поместилась."
            )
            return False

        # Re-fetch post reactions to get the exact current list on the post
        try:
            fresh_msg = await client.get_messages(entity, ids=post_id)
            if fresh_msg:
                existing_on_post = _extract_post_reactions(fresh_msg)
        except Exception:
            pass

        fallback = _pick_existing_reaction(existing_on_post, custom_pool, standard_pool, excluded_keys)
        if fallback is None:
            console.print(f"  [red]✗[/red] Пост #{post_id}: лимит реакций ({reactions_limit}) исчерпан.")
            return False

        try:
            await client(
                functions.messages.SendReactionRequest(
                    peer=entity,
                    msg_id=post_id,
                    reaction=[fallback],
                )
            )
            console.print(
                f"  [green]✓[/green] Пост #{post_id}: поставлена реакция {_format_reaction(fallback, custom_alts)} (лимит {reactions_limit})"
            )
            return True
        except Exception as inner_exc:
            console.print(f"  [red]✗[/red] Пост #{post_id}: {inner_exc}")
            return False
    except (PremiumAccountRequiredError, ReactionInvalidError):
        if fixed_reaction is not None:
            console.print(
                f"  [red]✗[/red] Пост #{post_id}: выбранная реакция недоступна для этого аккаунта."
            )
            return False

        if chosen in custom_pool:
            custom_pool.remove(chosen)

        fallback_pool = custom_pool if custom_pool else standard_pool
        if not fallback_pool:
            console.print(f"  [red]✗[/red] Пост #{post_id}: реакция недоступна для аккаунта.")
            return False

        fallback = random.choice(fallback_pool)
        try:
            await client(
                functions.messages.SendReactionRequest(
                    peer=entity,
                    msg_id=post_id,
                    reaction=[fallback],
                )
            )
            console.print(
                f"  [green]✓[/green] Пост #{post_id}: поставлена реакция {_format_reaction(fallback, custom_alts)}"
            )
            return True
        except Exception as inner_exc:
            console.print(f"  [red]✗[/red] Пост #{post_id}: {inner_exc}")
            return False


async def _sleep_human_post_delay(post_idx: int, total_posts: int) -> None:
    """Sleep a short randomized interval between posts."""
    if post_idx >= total_posts - 1:
        return
    delay = random.uniform(0.6, 1.8)
    if random.random() < 0.1:
        delay += random.uniform(0.8, 1.6)
    await asyncio.sleep(delay)


async def _sleep_between_accounts(acc_idx: int, total_accounts: int, console: Console) -> None:
    """Sleep a short randomized delay between accounts."""
    if acc_idx >= total_accounts - 1:
        return
    delay = random.uniform(1.2, 3.2)
    if random.random() < 0.1:
        delay += random.uniform(1.0, 2.2)
    console.print(f"[dim]⏳ Пауза {delay:.1f} сек. перед следующим аккаунтом...[/dim]")
    await asyncio.sleep(delay)


def build_proportional_assignments(
    weighted_reactions: list[tuple[types.TypeReaction, float]],
    count: int,
) -> list[types.TypeReaction]:
    """
    Distribute `count` slots across `weighted_reactions` using largest-remainder rounding,
    then shuffle the resulting list so assignments are randomized across accounts.
    """
    if count <= 0 or not weighted_reactions:
        return []
    total_weight = sum(max(0.0, float(w)) for _, w in weighted_reactions)
    if total_weight <= 0:
        return [random.choice([r for r, _ in weighted_reactions]) for _ in range(count)]

    exact_shares = [(r, (max(0.0, float(w)) / total_weight) * count) for r, w in weighted_reactions]
    counts = [int(share) for _, share in exact_shares]
    remainders = [
        (share - int(share), random.random(), idx)
        for idx, (_, share) in enumerate(exact_shares)
    ]
    remainder_slots = count - sum(counts)
    remainders.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, idx in remainders[:remainder_slots]:
        counts[idx] += 1

    result: list[types.TypeReaction] = []
    for (r, _), qty in zip(weighted_reactions, counts):
        result.extend([r] * qty)
    random.shuffle(result)
    return result


async def _run_reactions_for_accounts(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    target: str | types.PeerChannel,
    console: Console,
    post_count: int | None = None,
    msg_id: int | None = None,
    fixed_reaction: types.TypeReaction | None = None,
    category_key: str | None = None,
    excluded_keys: set[tuple[str, Any]] | None = None,
    weighted_reactions: list[tuple[types.TypeReaction, float]] | None = None,
    use_proportions: bool = False,
) -> None:
    """
    Send reactions from `selected_accounts` to either a single `msg_id` or last `post_count` posts
    without subscribing to the channel.
    """
    accounts_order = list(selected_accounts)
    random.shuffle(accounts_order)
    post_assignments: dict[int, list[types.TypeReaction]] = {}

    for acc_idx, acc in enumerate(accounts_order):
        label = format_account_label(acc)
        session_str = acc.get("session", "")
        if not session_str:
            console.print(f"[red]{label}: отсутствует токен сессии, пропуск.[/red]")
            continue

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                console.print(f"[red]{label}: сессия недействительна, пропуск.[/red]")
                continue

            me = await client.get_me()
            is_premium = bool(getattr(me, "premium", False))

            if is_premium != bool(acc.get("is_premium", False)):
                acc["is_premium"] = is_premium
                upsert_account(acc)

            try:
                entity = await client.get_entity(target)
            except ChannelPrivateError:
                console.print(
                    f"[red]{label}: канал приватный или недоступен без подписки, пропуск.[/red]"
                )
                continue
            except Exception as exc:
                console.print(f"[red]{label}: не удалось найти канал '{target}': {exc}[/red]")
                continue

            posts: list[types.Message] = []
            if msg_id is not None:
                msg = await client.get_messages(entity, ids=msg_id)
                if not msg or isinstance(msg, types.MessageService):
                    console.print(f"[yellow]{label}: пост #{msg_id} не найден или является сервисным.[/yellow]")
                    continue
                posts.append(msg)
            else:
                limit = (post_count or 1) * 2
                async for msg in client.iter_messages(entity, limit=limit):
                    if isinstance(msg, types.MessageService):
                        continue
                    posts.append(msg)
                    if len(posts) >= (post_count or 1):
                        break

            if not posts:
                console.print(f"[yellow]{label}: в канале не найдено постов.[/yellow]")
                continue

            standard_pool, custom_pool, reactions_limit = await _get_channel_reaction_pools(client, entity, posts)
            positive_standard = _filter_positive_reactions(standard_pool)
            custom_alts = await _resolve_custom_emoji_alts(client, custom_pool)

            if category_key is not None:
                active_standard, active_custom = filter_reactions_by_category(
                    positive_standard, custom_pool, category_key
                )
            else:
                active_standard, active_custom = positive_standard, custom_pool

            if excluded_keys:
                active_standard = [
                    r for r in active_standard if _reaction_key(r) not in excluded_keys
                ]
                active_custom = [
                    r for r in active_custom if _reaction_key(r) not in excluded_keys
                ]

            if fixed_reaction is None and not weighted_reactions and not active_custom and not active_standard:
                console.print(
                    f"[yellow]{label}: в канале нет доступных реакций для выбранного режима.[/yellow]"
                )
                continue

            if fixed_reaction is not None:
                mode_info = f"выбранная реакция: {_format_reaction(fixed_reaction, custom_alts)}"
            elif weighted_reactions:
                if len(weighted_reactions) == 1:
                    mode_info = f"выбранная реакция: {_format_reaction(weighted_reactions[0][0], custom_alts)}"
                elif use_proportions:
                    parts = ", ".join(
                        f"{_format_reaction(r, custom_alts)} ({w:g})" for r, w in weighted_reactions
                    )
                    mode_info = f"по пропорциям: {parts}"
                else:
                    parts = " ".join(_format_reaction(r, custom_alts) for r, _ in weighted_reactions)
                    mode_info = f"случайно из выбранных: {parts}"
            elif category_key is not None:
                cat_title = "⭐ Премиум / кастомные" if category_key == "custom" else REACTION_CATEGORIES.get(category_key, (category_key,))[0]
                mode_info = f"категория «{cat_title}» (лимит на пост: {reactions_limit})"
            elif excluded_keys:
                mode_info = (
                    f"случайная с исключениями (премиум: {len(active_custom)}, "
                    f"обычных: {len(active_standard)}, лимит: {reactions_limit})"
                )
            else:
                mode_info = (
                    f"кастомных/премиум: {len(active_custom)} (в приоритете), "
                    f"обычных положительных/нейтральных: {len(active_standard)}, "
                    f"лимит на пост: {reactions_limit}"
                )

            console.print(f"[cyan]{label}:[/cyan] постов: {len(posts)}, {mode_info}.")

            # Register views on the posts from this account before reacting
            try:
                await client(
                    functions.messages.GetMessagesViewsRequest(
                        peer=entity,
                        id=[p.id for p in posts],
                        increment=True,
                    )
                )
            except Exception:
                pass

            success_count = 0
            local_custom = list(active_custom)
            for post_idx, post in enumerate(posts):
                chosen_fixed = fixed_reaction
                if chosen_fixed is None and weighted_reactions:
                    if len(weighted_reactions) == 1:
                        chosen_fixed = weighted_reactions[0][0]
                    elif use_proportions:
                        if post.id not in post_assignments:
                            post_assignments[post.id] = build_proportional_assignments(
                                weighted_reactions, len(accounts_order)
                            )
                        chosen_fixed = post_assignments[post.id][acc_idx]
                    else:
                        chosen_fixed = random.choice([r for r, _ in weighted_reactions])

                try:
                    ok = await _send_reaction_for_post(
                        client=client,
                        entity=entity,
                        post=post,
                        custom_pool=local_custom,
                        standard_pool=active_standard,
                        reactions_limit=reactions_limit,
                        fixed_reaction=chosen_fixed,
                        custom_alts=custom_alts,
                        console=console,
                        excluded_keys=excluded_keys,
                    )
                    if ok:
                        success_count += 1
                        record_reaction(
                            user_id=me.id,
                            target=_target_to_str(target),
                            channel_title=getattr(entity, "title", str(target)),
                            msg_id=post.id,
                        )
                except FloodWaitError as e:
                    console.print(f"  [yellow]⏳ FloodWait {e.seconds} сек. на посте #{post.id}.[/yellow]")
                    if e.seconds <= 30:
                        await asyncio.sleep(e.seconds + 1)
                    else:
                        console.print(f"  [yellow]Пропуск оставшихся постов для {label}.[/yellow]")
                        break
                except Exception as exc:
                    console.print(f"  [red]✗[/red] Пост #{post.id}: {exc}")

                await _sleep_human_post_delay(post_idx, len(posts))

            console.print(
                f"[bold green]{label}: готово ({success_count}/{len(posts)} реакций).[/bold green]"
            )
        except Exception as exc:
            console.print(f"[red]{label}: ошибка подключения: {exc}[/red]")
        finally:
            await client.disconnect()

        await _sleep_between_accounts(acc_idx, len(accounts_order), console)


async def react_to_channel_posts(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    channel_link: str,
    post_count: int,
    console: Console,
    fixed_reaction: types.TypeReaction | None = None,
    category_key: str | None = None,
    excluded_keys: set[tuple[str, Any]] | None = None,
    weighted_reactions: list[tuple[types.TypeReaction, float]] | None = None,
    use_proportions: bool = False,
) -> None:
    """
    Send reactions from `selected_accounts` to the last `post_count` posts
    without subscribing to the channel.
    """
    target = normalize_channel_link(channel_link)
    if not target:
        console.print("[red]Пустая ссылка на канал.[/red]")
        return

    await _run_reactions_for_accounts(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        target=target,
        console=console,
        post_count=post_count,
        fixed_reaction=fixed_reaction,
        category_key=category_key,
        excluded_keys=excluded_keys,
        weighted_reactions=weighted_reactions,
        use_proportions=use_proportions,
    )


async def react_to_single_post(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    target: str | types.PeerChannel,
    msg_id: int,
    console: Console,
    fixed_reaction: types.TypeReaction | None = None,
    category_key: str | None = None,
    excluded_keys: set[tuple[str, Any]] | None = None,
    weighted_reactions: list[tuple[types.TypeReaction, float]] | None = None,
    use_proportions: bool = False,
) -> None:
    """
    Send reactions from `selected_accounts` to a specific post `msg_id`
    in `target` without subscribing to the channel.
    """
    await _run_reactions_for_accounts(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        target=target,
        console=console,
        msg_id=msg_id,
        fixed_reaction=fixed_reaction,
        category_key=category_key,
        excluded_keys=excluded_keys,
        weighted_reactions=weighted_reactions,
        use_proportions=use_proportions,
    )


async def _apply_remove_or_replace_for_post(
    client: TelegramClient,
    entity: Any,
    post: types.Message,
    action: str,
    match_key: tuple[str, Any] | None,
    replace_with_fixed: types.TypeReaction | None,
    custom_pool: list[types.TypeReaction],
    standard_pool: list[types.TypeReaction],
    reactions_limit: int,
    custom_alts: dict[int, str],
    title_prefix: str,
    console: Console,
) -> bool:
    """
    Remove or replace the current account's reaction on `post`.
    If `match_key` is set, only acts when the account placed that specific reaction.
    Returns True if the post's reaction was removed/replaced.
    """
    post_id = post.id
    my_reactions = _get_my_chosen_reactions(post)

    if match_key is not None:
        if not any(_reaction_key(r) == match_key for r in my_reactions):
            console.print(f"  [dim]— {title_prefix}Пост #{post_id}: другая реакция или реакции нет, пропуск[/dim]")
            return False
    elif action == "replace" and not my_reactions:
        console.print(f"  [dim]— {title_prefix}Пост #{post_id}: реакции нет, пропуск[/dim]")
        return False

    if action == "remove":
        await client(
            functions.messages.SendReactionRequest(
                peer=entity,
                msg_id=post_id,
                reaction=[],
            )
        )
        console.print(f"  [green]✓[/green] {title_prefix}Пост #{post_id}: реакция убрана")
        return True

    # action == "replace"
    my_keys = {_reaction_key(r) for r in my_reactions}
    avail_custom = [r for r in custom_pool if _reaction_key(r) not in my_keys]
    avail_std = [r for r in standard_pool if _reaction_key(r) not in my_keys]

    ok = await _send_reaction_for_post(
        client=client,
        entity=entity,
        post=post,
        custom_pool=avail_custom,
        standard_pool=avail_std,
        reactions_limit=reactions_limit,
        fixed_reaction=replace_with_fixed,
        custom_alts=custom_alts,
        console=console,
        excluded_keys=my_keys,
    )
    return ok


def _resolve_weighted_choice(
    weighted_reactions: list[tuple[types.TypeReaction, float]] | None,
    use_proportions: bool,
    post_assignments: dict[Any, list[types.TypeReaction]],
    assignment_key: Any,
    acc_idx: int,
    total_accounts: int,
) -> types.TypeReaction | None:
    """Resolve the reaction to place for a specific account & post from weighted_reactions."""
    if not weighted_reactions:
        return None
    if len(weighted_reactions) == 1:
        return weighted_reactions[0][0]
    if use_proportions:
        if assignment_key not in post_assignments:
            post_assignments[assignment_key] = build_proportional_assignments(
                weighted_reactions, total_accounts
            )
        return post_assignments[assignment_key][acc_idx]
    return random.choice([r for r, _ in weighted_reactions])


async def remove_reactions_from_records(
    api_id: int,
    api_hash: str,
    records: list[dict[str, Any]],
    console: Console,
    action: str = "remove",
    match_reaction: types.TypeReaction | None = None,
    replace_with_fixed: types.TypeReaction | None = None,
    weighted_reactions: list[tuple[types.TypeReaction, float]] | None = None,
    use_proportions: bool = False,
) -> None:
    """
    Remove or replace previously placed reactions for the given history records.
    If `match_reaction` is provided, only accounts that placed that reaction will act.
    """
    accounts_by_id = {
        acc.get("user_id"): acc
        for acc in load_accounts()
        if acc.get("user_id") is not None
    }

    grouped: dict[int, list[dict[str, Any]]] = {}
    for rec in records:
        uid = rec.get("user_id")
        if uid is not None:
            grouped.setdefault(uid, []).append(rec)

    cleared_records: list[dict[str, Any]] = []
    grouped_items = list(grouped.items())
    random.shuffle(grouped_items)
    match_key = _reaction_key(match_reaction) if match_reaction is not None else None
    post_assignments: dict[Any, list[types.TypeReaction]] = {}

    for acc_idx, (uid, user_records) in enumerate(grouped_items):
        acc = accounts_by_id.get(uid)
        if not acc or not acc.get("session"):
            console.print(
                f"[yellow]Аккаунт ID {uid} не найден в сохранённых или нет токена, пропуск.[/yellow]"
            )
            continue

        label = format_account_label(acc)
        client = TelegramClient(StringSession(acc["session"]), api_id, api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                console.print(f"[red]{label}: сессия недействительна, пропуск.[/red]")
                continue

            entity_cache: dict[str, Any] = {}
            pool_cache: dict[str, tuple[list[types.TypeReaction], list[types.TypeReaction], int, dict[int, str]]] = {}
            done_count = 0

            for rec_idx, rec in enumerate(user_records):
                target_str = str(rec.get("target", ""))
                msg_id = rec.get("msg_id")
                if not target_str or not isinstance(msg_id, int):
                    continue

                if target_str not in entity_cache:
                    try:
                        entity_cache[target_str] = await client.get_entity(_str_to_target(target_str))
                    except Exception as exc:
                        console.print(f"[red]{label}: не удалось открыть канал '{target_str}': {exc}[/red]")
                        entity_cache[target_str] = None

                entity = entity_cache[target_str]
                if entity is None:
                    continue

                try:
                    msg = await client.get_messages(entity, ids=msg_id)
                    if not msg or isinstance(msg, types.MessageService):
                        continue

                    if action == "replace" and target_str not in pool_cache:
                        std_p, cust_p, r_lim = await _get_channel_reaction_pools(client, entity, [msg])
                        pos_std = _filter_positive_reactions(std_p)
                        c_alts = await _resolve_custom_emoji_alts(client, cust_p)
                        pool_cache[target_str] = (cust_p, pos_std, r_lim, c_alts)

                    cust_p, pos_std, r_lim, c_alts = pool_cache.get(
                        target_str, ([], [], DEFAULT_MAX_REACTIONS_PER_POST, {})
                    )
                    title = rec.get("channel_title") or target_str
                    target_fixed = replace_with_fixed or _resolve_weighted_choice(
                        weighted_reactions,
                        use_proportions,
                        post_assignments,
                        (target_str, msg_id),
                        acc_idx,
                        len(grouped_items),
                    )
                    ok = await _apply_remove_or_replace_for_post(
                        client=client,
                        entity=entity,
                        post=msg,
                        action=action,
                        match_key=match_key,
                        replace_with_fixed=target_fixed,
                        custom_pool=list(cust_p),
                        standard_pool=pos_std,
                        reactions_limit=r_lim,
                        custom_alts=c_alts,
                        title_prefix=f"{title} | ",
                        console=console,
                    )
                    if ok:
                        done_count += 1
                        if action == "remove":
                            cleared_records.append(rec)
                except FloodWaitError as e:
                    console.print(f"  [yellow]⏳ FloodWait {e.seconds} сек. на посте #{msg_id}.[/yellow]")
                    if e.seconds <= 30:
                        await asyncio.sleep(e.seconds + 1)
                    else:
                        break
                except Exception as exc:
                    console.print(f"  [red]✗[/red] Пост #{msg_id}: {exc}")

                await _sleep_human_post_delay(rec_idx, len(user_records))

            verb = "убрано" if action == "remove" else "заменено"
            console.print(
                f"[bold green]{label}: {verb} реакций: {done_count}/{len(user_records)}.[/bold green]"
            )
        except Exception as exc:
            console.print(f"[red]{label}: ошибка подключения: {exc}[/red]")
        finally:
            await client.disconnect()

        await _sleep_between_accounts(acc_idx, len(grouped_items), console)

    if cleared_records:
        remove_reaction_records(cleared_records)


async def remove_reactions_by_target(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    target: str | types.PeerChannel,
    console: Console,
    post_count: int | None = None,
    msg_id: int | None = None,
    action: str = "remove",
    match_reaction: types.TypeReaction | None = None,
    replace_with_fixed: types.TypeReaction | None = None,
    weighted_reactions: list[tuple[types.TypeReaction, float]] | None = None,
    use_proportions: bool = False,
) -> None:
    """
    Remove or replace reactions placed by `selected_accounts` on a specific `msg_id`
    or the last `post_count` posts of `target`.
    """
    target_str = _target_to_str(target)
    cleared_records: list[dict[str, Any]] = []
    accounts_order = list(selected_accounts)
    random.shuffle(accounts_order)
    match_key = _reaction_key(match_reaction) if match_reaction is not None else None
    post_assignments: dict[Any, list[types.TypeReaction]] = {}

    for acc_idx, acc in enumerate(accounts_order):
        label = format_account_label(acc)
        session_str = acc.get("session", "")
        if not session_str:
            console.print(f"[red]{label}: отсутствует токен сессии, пропуск.[/red]")
            continue

        client = TelegramClient(StringSession(session_str), api_id, api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                console.print(f"[red]{label}: сессия недействительна, пропуск.[/red]")
                continue

            me = await client.get_me()
            try:
                entity = await client.get_entity(target)
            except Exception as exc:
                console.print(f"[red]{label}: не удалось найти канал '{target}': {exc}[/red]")
                continue

            posts: list[types.Message] = []
            if msg_id is not None:
                msg = await client.get_messages(entity, ids=msg_id)
                if msg and not isinstance(msg, types.MessageService):
                    posts.append(msg)
            else:
                limit = (post_count or 1) * 2
                async for msg in client.iter_messages(entity, limit=limit):
                    if isinstance(msg, types.MessageService):
                        continue
                    posts.append(msg)
                    if len(posts) >= (post_count or 1):
                        break

            if not posts:
                console.print(f"[yellow]{label}: посты не найдены.[/yellow]")
                continue

            cust_p: list[types.TypeReaction] = []
            pos_std: list[types.TypeReaction] = []
            r_lim = DEFAULT_MAX_REACTIONS_PER_POST
            c_alts: dict[int, str] = {}
            if action == "replace":
                std_p, cust_p, r_lim = await _get_channel_reaction_pools(client, entity, posts)
                pos_std = _filter_positive_reactions(std_p)
                c_alts = await _resolve_custom_emoji_alts(client, cust_p)

            done_count = 0
            for pid_idx, post in enumerate(posts):
                try:
                    target_fixed = replace_with_fixed or _resolve_weighted_choice(
                        weighted_reactions,
                        use_proportions,
                        post_assignments,
                        post.id,
                        acc_idx,
                        len(accounts_order),
                    )
                    ok = await _apply_remove_or_replace_for_post(
                        client=client,
                        entity=entity,
                        post=post,
                        action=action,
                        match_key=match_key,
                        replace_with_fixed=target_fixed,
                        custom_pool=list(cust_p),
                        standard_pool=pos_std,
                        reactions_limit=r_lim,
                        custom_alts=c_alts,
                        title_prefix="",
                        console=console,
                    )
                    if ok:
                        done_count += 1
                        if action == "remove":
                            cleared_records.append(
                                {"user_id": me.id, "target": target_str, "msg_id": post.id}
                            )
                except FloodWaitError as e:
                    console.print(f"  [yellow]⏳ FloodWait {e.seconds} сек. на посте #{post.id}.[/yellow]")
                    if e.seconds <= 30:
                        await asyncio.sleep(e.seconds + 1)
                    else:
                        break
                except Exception as exc:
                    console.print(f"  [red]✗[/red] Пост #{post.id}: {exc}")

                await _sleep_human_post_delay(pid_idx, len(posts))

            verb = "убрано" if action == "remove" else "заменено"
            console.print(
                f"[bold green]{label}: {verb} реакций: {done_count}/{len(posts)}.[/bold green]"
            )
        except Exception as exc:
            console.print(f"[red]{label}: ошибка подключения: {exc}[/red]")
        finally:
            await client.disconnect()

        await _sleep_between_accounts(acc_idx, len(accounts_order), console)

    if cleared_records:
        remove_reaction_records(cleared_records)
