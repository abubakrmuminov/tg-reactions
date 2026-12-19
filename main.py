import asyncio
from pathlib import Path
from typing import Any

import questionary
from rich.console import Console
from rich.panel import Panel
from telethon import types

from config import (
    BASE_DIR,
    export_accounts_to_file,
    format_account_label,
    import_accounts_from_file,
    load_accounts,
    load_config,
    load_reaction_history,
    save_config,
)
from tg_client import (
    REACTION_CATEGORIES,
    add_account_interactive,
    fetch_channel_reactions_preview,
    filter_reactions_by_category,
    import_account_by_session,
    logout_and_delete_accounts,
    normalize_channel_link,
    parse_post_link,
    react_to_channel_posts,
    react_to_single_post,
    reaction_key,
    remove_reactions_by_target,
    remove_reactions_from_records,
    str_to_target,
)

console = Console()


async def ensure_api_credentials() -> tuple[int, str] | None:
    """Ensure api_id and api_hash are configured, prompting the user if missing."""
    config = load_config()
    api_id = config.get("api_id")
    api_hash = config.get("api_hash")

    if isinstance(api_id, int) and isinstance(api_hash, str) and api_hash.strip():
        return api_id, api_hash.strip()

    console.print(
        Panel(
            "Для работы с Telegram API нужны [bold]api_id[/bold] и [bold]api_hash[/bold].\n"
            "Их можно получить на сайте [link=https://my.telegram.org]https://my.telegram.org[/link] (раздел API development tools).",
            title="Настройка Telegram API",
            border_style="cyan",
        )
    )

    raw_id = await questionary.text(
        "Введите api_id:",
        validate=lambda v: v.strip().isdigit() or "api_id должен быть числом",
    ).ask_async()
    if not raw_id:
        return None

    raw_hash = await questionary.text(
        "Введите api_hash:",
        validate=lambda v: len(v.strip()) > 0 or "api_hash не может быть пустым",
    ).ask_async()
    if not raw_hash:
        return None

    api_id = int(raw_id.strip())
    api_hash = raw_hash.strip()
    save_config({"api_id": api_id, "api_hash": api_hash})
    console.print("[green]Настройки API сохранены в config.json.[/green]")
    return api_id, api_hash


async def configure_api_menu() -> None:
    """Allow updating api_id and api_hash."""
    config = load_config()
    current_id = str(config.get("api_id", ""))
    current_hash = str(config.get("api_hash", ""))

    raw_id = await questionary.text(
        "Введите новый api_id:",
        default=current_id,
        validate=lambda v: v.strip().isdigit() or "api_id должен быть числом",
    ).ask_async()
    if not raw_id:
        return

    raw_hash = await questionary.text(
        "Введите новый api_hash:",
        default=current_hash,
        validate=lambda v: len(v.strip()) > 0 or "api_hash не может быть пустым",
    ).ask_async()
    if not raw_hash:
        return

    save_config({"api_id": int(raw_id.strip()), "api_hash": raw_hash.strip()})
    console.print("[green]Настройки API обновлены.[/green]")


async def select_accounts_prompt(accounts: list[dict[str, Any]], title: str) -> list[dict[str, Any]]:
    """Prompt the user to select one or more accounts via checkboxes."""
    choices = [
        questionary.Choice(title=format_account_label(acc), value=acc)
        for acc in accounts
    ]
    selected = await questionary.checkbox(
        title,
        choices=choices,
        instruction="(Пробел — выбрать/снять, A — выбрать все, Enter — подтвердить)",
    ).ask_async()
    return selected or []


def _build_reaction_choices(
    custom_pool: list[types.TypeReaction],
    standard_pool: list[types.TypeReaction],
    custom_alts: dict[int, str],
) -> list[questionary.Choice]:
    """Build questionary Choice items for custom and standard reactions."""
    choices: list[questionary.Choice] = []
    for r in custom_pool:
        alt = custom_alts.get(r.document_id, "⭐") if isinstance(r, types.ReactionCustomEmoji) else "⭐"
        doc_id = r.document_id if isinstance(r, types.ReactionCustomEmoji) else ""
        choices.append(questionary.Choice(f"⭐ {alt} (премиум, id:{doc_id})", value=r))
    for r in standard_pool:
        emoji = r.emoticon if isinstance(r, types.ReactionEmoji) else str(r)
        choices.append(questionary.Choice(emoji, value=r))
    return choices


def parse_proportions(raw: str, expected_count: int) -> list[float] | None:
    """
    Parse a proportion string like '30/40/30', '50 50', or '2,1,1' into floats.
    Returns None if invalid.
    """
    cleaned = raw.strip().replace("/", " ").replace(",", " ").replace(":", " ")
    parts = [p for p in cleaned.split() if p]
    if len(parts) != expected_count:
        return None
    weights: list[float] = []
    for p in parts:
        try:
            val = float(p)
        except ValueError:
            return None
        if val < 0:
            return None
        weights.append(val)
    if sum(weights) <= 0:
        return None
    return weights


async def _ask_multi_reaction_distribution(
    choices: list[questionary.Choice],
) -> tuple[list[tuple[types.TypeReaction, float]], bool] | None:
    """
    Let the user select 1 or more reactions, and if >=2, choose between
    random distribution or custom proportions (e.g. 30/40/30).
    Returns (weighted_reactions, use_proportions) or None if cancelled.
    """
    selected = await questionary.checkbox(
        "Выберите одну или несколько реакций:",
        choices=choices,
        instruction="(Пробел — выбрать/снять, Enter — подтвердить)",
    ).ask_async()

    if not selected:
        return None

    if len(selected) == 1:
        return [(selected[0], 1.0)], False

    dist_mode = await questionary.select(
        f"Выбрано реакций: {len(selected)}. Как распределять их между аккаунтами?",
        choices=[
            questionary.Choice("🎲 Случайно между выбранными", value="random"),
            questionary.Choice("⚖️ По пропорциям (например, 30/40/30)", value="proportions"),
        ],
    ).ask_async()

    if dist_mode is None:
        return None

    if dist_mode == "random":
        return [(r, 1.0) for r in selected], False

    labels_by_val = {c.value: c.title for c in choices}
    ordered_desc = ", ".join(
        f"{i + 1}) {labels_by_val.get(r, str(r))}" for i, r in enumerate(selected)
    )
    console.print(f"[cyan]Порядок выбранных реакций:[/cyan] {ordered_desc}")

    example = "/".join(["50"] * len(selected)) if len(selected) == 2 else "/".join(["30"] * len(selected))
    raw_weights = await questionary.text(
        f"Введите пропорции через '/' или пробел (например {example}):",
        validate=lambda v: (
            parse_proportions(v, len(selected)) is not None
            or f"Введите {len(selected)} неотрицательных чисел (сумма > 0), например {example}"
        ),
    ).ask_async()

    if not raw_weights:
        return None

    weights = parse_proportions(raw_weights, len(selected))
    if not weights:
        return None

    return list(zip(selected, weights)), True


async def choose_reaction_mode(
    api_id: int,
    api_hash: str,
    selected_accounts: list[dict[str, Any]],
    target: str | types.PeerChannel,
    msg_id: int | None = None,
    post_count: int = 5,
) -> tuple[
    bool,
    types.TypeReaction | None,
    str | None,
    set[tuple[str, Any]] | None,
    list[tuple[types.TypeReaction, float]] | None,
    bool,
]:
    """
    Ask the user how to place reactions (random, random with exclusions, category,
    or 1+ chosen reactions with random/proportional distribution).
    Returns (confirmed, fixed_reaction, category_key, excluded_keys, weighted_reactions, use_proportions).
    """
    mode = await questionary.select(
        "Как ставить реакции?",
        choices=[
            questionary.Choice(
                "🎲 Случайная (сначала премиум, иначе обычная положительная/нейтральная)",
                value="random",
            ),
            questionary.Choice(
                "🚫 Случайная с исключениями (все кроме выбранных)",
                value="exclude",
            ),
            questionary.Choice(
                "📂 По категориям (выбрать тематику реакций)",
                value="category",
            ),
            questionary.Choice(
                "🎯 Выбрать реакции (одну, несколько рандомно или по пропорциям)",
                value="specific",
            ),
            questionary.Choice("↩️ Отмена", value="cancel"),
        ],
    ).ask_async()

    if mode is None or mode == "cancel":
        return False, None, None, None, None, False

    if mode == "random":
        return True, None, None, None, None, False

    console.print("[cyan]Загружаю доступные реакции канала...[/cyan]")
    custom_pool, standard_pool, custom_alts = await fetch_channel_reactions_preview(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        target=target,
        console=console,
        msg_id=msg_id,
        post_count=post_count,
    )

    if not custom_pool and not standard_pool:
        console.print("[yellow]Не удалось получить доступные реакции для этого канала.[/yellow]")
        return False, None, None, None, None, False

    if mode == "exclude":
        choices = _build_reaction_choices(custom_pool, standard_pool, custom_alts)
        excluded = await questionary.checkbox(
            "Выберите реакции, которые нужно ИСКЛЮЧИТЬ из случайного выбора:",
            choices=choices,
            instruction="(Пробел — исключить/вернуть, Enter — подтвердить)",
        ).ask_async()
        if excluded is None:
            return False, None, None, None, None, False
        excluded_keys = {reaction_key(r) for r in excluded}
        if len(excluded_keys) >= len(custom_pool) + len(standard_pool):
            console.print("[yellow]Вы исключили все доступные реакции.[/yellow]")
            return False, None, None, None, None, False
        return True, None, None, excluded_keys, None, False

    if mode == "category":
        cat_choices: list[questionary.Choice] = []
        if custom_pool:
            cat_choices.append(
                questionary.Choice(
                    f"⭐ Премиум / кастомные ({len(custom_pool)} шт.)",
                    value="custom",
                )
            )
        for key, (title, emojis) in REACTION_CATEGORIES.items():
            matched_std, _ = filter_reactions_by_category(standard_pool, custom_pool, key)
            if matched_std:
                preview = " ".join(
                    r.emoticon for r in matched_std[:6] if isinstance(r, types.ReactionEmoji)
                )
                cat_choices.append(
                    questionary.Choice(f"{title} ({preview})", value=key)
                )

        if not cat_choices:
            console.print("[yellow]В этом канале нет реакций, подходящих под категории.[/yellow]")
            return False, None, None, None, None, False

        chosen_cat = await questionary.select(
            "Выберите категорию реакций:",
            choices=cat_choices,
        ).ask_async()
        if chosen_cat is None:
            return False, None, None, None, None, False
        return True, None, chosen_cat, None, None, False

    choices = _build_reaction_choices(custom_pool, standard_pool, custom_alts)
    dist_res = await _ask_multi_reaction_distribution(choices)
    if dist_res is None:
        return False, None, None, None, None, False

    weighted_reactions, use_proportions = dist_res
    return True, None, None, None, weighted_reactions, use_proportions


async def handle_choose_channel(api_id: int, api_hash: str) -> None:
    """Handle the 'Выбрать канал' flow."""
    accounts = load_accounts()
    if not accounts:
        console.print("[yellow]Нет добавленных аккаунтов. Сначала добавьте хотя бы один аккаунт.[/yellow]")
        return

    channel_link = await questionary.text(
        "Введите ссылку на канал (например, https://t.me/channelname или @channelname):"
    ).ask_async()
    if not channel_link or not channel_link.strip():
        console.print("[yellow]Отменено.[/yellow]")
        return

    target = normalize_channel_link(channel_link)
    if not target:
        console.print("[red]Некорректная ссылка на канал.[/red]")
        return

    selected_accounts = await select_accounts_prompt(
        accounts, "Выберите аккаунты для постановки реакций:"
    )
    if not selected_accounts:
        console.print("[yellow]Аккаунты не выбраны.[/yellow]")
        return

    raw_count = await questionary.text(
        "Сколько последних постов обработать?",
        default="5",
        validate=lambda v: (v.strip().isdigit() and int(v.strip()) > 0)
        or "Введите положительное целое число",
    ).ask_async()
    if not raw_count:
        console.print("[yellow]Отменено.[/yellow]")
        return

    post_count = int(raw_count.strip())
    ok, fixed_reaction, category_key, excluded_keys, weighted_reactions, use_proportions = await choose_reaction_mode(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        target=target,
        post_count=post_count,
    )
    if not ok:
        console.print("[yellow]Отменено.[/yellow]")
        return

    console.print()
    await react_to_channel_posts(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        channel_link=channel_link.strip(),
        post_count=post_count,
        console=console,
        fixed_reaction=fixed_reaction,
        category_key=category_key,
        excluded_keys=excluded_keys,
        weighted_reactions=weighted_reactions,
        use_proportions=use_proportions,
    )


async def handle_choose_post(api_id: int, api_hash: str) -> None:
    """Handle the 'Выбрать пост' flow."""
    accounts = load_accounts()
    if not accounts:
        console.print("[yellow]Нет добавленных аккаунтов. Сначала добавьте хотя бы один аккаунт.[/yellow]")
        return

    post_link = await questionary.text(
        "Введите ссылку на пост (например, https://t.me/channelname/123):"
    ).ask_async()
    if not post_link or not post_link.strip():
        console.print("[yellow]Отменено.[/yellow]")
        return

    parsed = parse_post_link(post_link)
    if not parsed:
        console.print(
            "[red]Не удалось распознать ссылку на пост. Формат: https://t.me/channelname/123 или https://t.me/c/123456789/123[/red]"
        )
        return

    target, msg_id = parsed
    selected_accounts = await select_accounts_prompt(
        accounts, "Выберите аккаунты для постановки реакции:"
    )
    if not selected_accounts:
        console.print("[yellow]Аккаунты не выбраны.[/yellow]")
        return

    ok, fixed_reaction, category_key, excluded_keys, weighted_reactions, use_proportions = await choose_reaction_mode(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        target=target,
        msg_id=msg_id,
    )
    if not ok:
        console.print("[yellow]Отменено.[/yellow]")
        return

    console.print()
    await react_to_single_post(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        target=target,
        msg_id=msg_id,
        console=console,
        fixed_reaction=fixed_reaction,
        category_key=category_key,
        excluded_keys=excluded_keys,
        weighted_reactions=weighted_reactions,
        use_proportions=use_proportions,
    )


async def _ask_remove_or_replace_options(
    api_id: int,
    api_hash: str,
    preview_accounts: list[dict[str, Any]],
    preview_target: str | types.PeerChannel,
    preview_msg_id: int | None = None,
) -> tuple[
    bool,
    str,
    types.TypeReaction | None,
    types.TypeReaction | None,
    list[tuple[types.TypeReaction, float]] | None,
    bool,
]:
    """
    Ask whether to remove all reactions, remove only a specific reaction,
    or replace reactions (with random or chosen reactions / proportions).
    Returns (confirmed, action, match_reaction, replace_with_fixed, weighted_reactions, use_proportions).
    """
    op = await questionary.select(
        "Что сделать с реакциями?",
        choices=[
            questionary.Choice("🗑 Удалить все реакции", value="remove_all"),
            questionary.Choice(
                "🎯 Удалить только конкретную реакцию (у тех аккаунтов, кто её поставил)",
                value="remove_specific",
            ),
            questionary.Choice("🔄 Заменить реакцию", value="replace"),
            questionary.Choice("↩️ Отмена", value="cancel"),
        ],
    ).ask_async()

    if op is None or op == "cancel":
        return False, "remove", None, None, None, False

    if op == "remove_all":
        return True, "remove", None, None, None, False

    console.print("[cyan]Загружаю доступные реакции канала...[/cyan]")
    custom_pool, standard_pool, custom_alts = await fetch_channel_reactions_preview(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=preview_accounts,
        target=preview_target,
        console=console,
        msg_id=preview_msg_id,
    )
    choices = _build_reaction_choices(custom_pool, standard_pool, custom_alts)
    if not choices:
        console.print("[yellow]Не удалось загрузить реакции канала.[/yellow]")
        return False, "remove", None, None, None, False

    if op == "remove_specific":
        chosen_match = await questionary.select(
            "Какую реакцию удалить (только аккаунты с ней удалят её)?",
            choices=choices,
        ).ask_async()
        if chosen_match is None:
            return False, "remove", None, None, None, False
        return True, "remove", chosen_match, None, None, False

    # op == "replace"
    which = await questionary.select(
        "Какие реакции заменять?",
        choices=[
            questionary.Choice("Все наши реакции на выбранных постах", value="any"),
            questionary.Choice("Только конкретную реакцию (у аккаунтов, кто поставил её)", value="specific"),
        ],
    ).ask_async()
    if which is None:
        return False, "replace", None, None, None, False

    match_reaction: types.TypeReaction | None = None
    if which == "specific":
        match_reaction = await questionary.select(
            "Какую реакцию заменить?",
            choices=choices,
        ).ask_async()
        if match_reaction is None:
            return False, "replace", None, None, None, False

    replace_mode = await questionary.select(
        "На что заменить?",
        choices=[
            questionary.Choice("🎲 На случайную (из доступных в канале)", value="random"),
            questionary.Choice(
                "🎯 На выбранные реакции (одну, несколько или по пропорциям)",
                value="specific",
            ),
        ],
    ).ask_async()
    if replace_mode is None:
        return False, "replace", None, None, None, False

    if replace_mode == "random":
        return True, "replace", match_reaction, None, None, False

    dist_res = await _ask_multi_reaction_distribution(choices)
    if dist_res is None:
        return False, "replace", None, None, None, False

    weighted_reactions, use_proportions = dist_res
    return True, "replace", match_reaction, None, weighted_reactions, use_proportions


async def handle_remove_reactions(api_id: int, api_hash: str) -> None:
    """Handle the 'Убрать / заменить реакции' flow."""
    sub_action = await questionary.select(
        "Выберите источник постов:",
        choices=[
            questionary.Choice("🕘 Посты, куда мы ставили раньше (из истории)", value="history"),
            questionary.Choice("🔗 Указать ссылку на пост или канал вручную", value="manual"),
            questionary.Choice("↩️ Назад", value="back"),
        ],
    ).ask_async()

    if sub_action is None or sub_action == "back":
        return

    if sub_action == "history":
        history = load_reaction_history()
        if not history:
            console.print("[yellow]История поставленных реакций пока пуста.[/yellow]")
            return

        grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for rec in history:
            t = str(rec.get("target", ""))
            mid = rec.get("msg_id")
            if t and isinstance(mid, int):
                grouped.setdefault((t, mid), []).append(rec)

        if not grouped:
            console.print("[yellow]В истории нет корректных записей.[/yellow]")
            return

        choices: list[questionary.Choice] = []
        for (t, mid), recs in reversed(list(grouped.items())):
            title = recs[0].get("channel_title") or t
            link_hint = f"t.me/{t}/{mid}"
            choices.append(
                questionary.Choice(
                    f"{title} | Пост #{mid} ({link_hint}) — {len(recs)} акк.",
                    value=recs,
                )
            )

        selected_groups = await questionary.checkbox(
            "Выберите посты:",
            choices=choices,
            instruction="(Пробел — выбрать/снять, A — выбрать все, Enter — подтвердить)",
        ).ask_async()

        if not selected_groups:
            console.print("[yellow]Посты не выбраны.[/yellow]")
            return

        records_to_clear = [rec for group in selected_groups for rec in group]
        accounts_by_id = {
            acc.get("user_id"): acc for acc in load_accounts() if acc.get("user_id") is not None
        }
        preview_accs = [
            accounts_by_id[rec["user_id"]]
            for rec in records_to_clear
            if rec.get("user_id") in accounts_by_id
        ]
        if not preview_accs:
            console.print("[yellow]Нет сохранённых аккаунтов для выбранных записей.[/yellow]")
            return

        first_rec = records_to_clear[0]
        ok, action, match_reaction, replace_with_fixed, weighted_reactions, use_proportions = await _ask_remove_or_replace_options(
            api_id=api_id,
            api_hash=api_hash,
            preview_accounts=preview_accs,
            preview_target=str_to_target(str(first_rec.get("target", ""))),
            preview_msg_id=first_rec.get("msg_id"),
        )
        if not ok:
            console.print("[yellow]Отменено.[/yellow]")
            return

        console.print()
        await remove_reactions_from_records(
            api_id=api_id,
            api_hash=api_hash,
            records=records_to_clear,
            console=console,
            action=action,
            match_reaction=match_reaction,
            replace_with_fixed=replace_with_fixed,
            weighted_reactions=weighted_reactions,
            use_proportions=use_proportions,
        )
        return

    # Manual link mode (post link or channel link)
    accounts = load_accounts()
    if not accounts:
        console.print("[yellow]Нет добавленных аккаунтов.[/yellow]")
        return

    raw_link = await questionary.text(
        "Введите ссылку на пост (https://t.me/chan/123) или канал (https://t.me/chan):"
    ).ask_async()
    if not raw_link or not raw_link.strip():
        console.print("[yellow]Отменено.[/yellow]")
        return

    parsed_post = parse_post_link(raw_link)
    selected_accounts = await select_accounts_prompt(
        accounts, "Выберите аккаунты:"
    )
    if not selected_accounts:
        console.print("[yellow]Аккаунты не выбраны.[/yellow]")
        return

    if parsed_post:
        target, msg_id = parsed_post
        ok, action, match_reaction, replace_with_fixed, weighted_reactions, use_proportions = await _ask_remove_or_replace_options(
            api_id=api_id,
            api_hash=api_hash,
            preview_accounts=selected_accounts,
            preview_target=target,
            preview_msg_id=msg_id,
        )
        if not ok:
            console.print("[yellow]Отменено.[/yellow]")
            return

        console.print()
        await remove_reactions_by_target(
            api_id=api_id,
            api_hash=api_hash,
            selected_accounts=selected_accounts,
            target=target,
            console=console,
            msg_id=msg_id,
            action=action,
            match_reaction=match_reaction,
            replace_with_fixed=replace_with_fixed,
            weighted_reactions=weighted_reactions,
            use_proportions=use_proportions,
        )
    else:
        target = normalize_channel_link(raw_link)
        if not target:
            console.print("[red]Некорректная ссылка.[/red]")
            return
        raw_count = await questionary.text(
            "Сколько последних постов обработать?",
            default="5",
            validate=lambda v: (v.strip().isdigit() and int(v.strip()) > 0)
            or "Введите положительное целое число",
        ).ask_async()
        if not raw_count:
            console.print("[yellow]Отменено.[/yellow]")
            return

        ok, action, match_reaction, replace_with_fixed, weighted_reactions, use_proportions = await _ask_remove_or_replace_options(
            api_id=api_id,
            api_hash=api_hash,
            preview_accounts=selected_accounts,
            preview_target=target,
        )
        if not ok:
            console.print("[yellow]Отменено.[/yellow]")
            return

        console.print()
        await remove_reactions_by_target(
            api_id=api_id,
            api_hash=api_hash,
            selected_accounts=selected_accounts,
            target=target,
            console=console,
            post_count=int(raw_count.strip()),
            action=action,
            match_reaction=match_reaction,
            replace_with_fixed=replace_with_fixed,
            weighted_reactions=weighted_reactions,
            use_proportions=use_proportions,
        )


async def handle_delete_accounts(api_id: int, api_hash: str) -> None:
    """Handle the 'Удалить аккаунт' flow."""
    accounts = load_accounts()
    if not accounts:
        console.print("[yellow]Список аккаунтов пуст.[/yellow]")
        return

    selected_accounts = await select_accounts_prompt(
        accounts, "Выберите аккаунты, с которых нужно выйти и удалить:"
    )
    if not selected_accounts:
        console.print("[yellow]Аккаунты не выбраны.[/yellow]")
        return

    confirmed = await questionary.confirm(
        f"Выйти из выбранных аккаунтов ({len(selected_accounts)} шт.) и удалить их токены?",
        default=False,
    ).ask_async()
    if not confirmed:
        console.print("[yellow]Отменено.[/yellow]")
        return

    await logout_and_delete_accounts(
        api_id=api_id,
        api_hash=api_hash,
        selected_accounts=selected_accounts,
        console=console,
    )


async def handle_import_export(api_id: int, api_hash: str) -> None:
    """Handle the 'Импорт / экспорт аккаунтов' submenu."""
    sub_action = await questionary.select(
        "Импорт / экспорт аккаунтов:",
        choices=[
            questionary.Choice("📤 Экспортировать аккаунты в файл", value="export_file"),
            questionary.Choice("📥 Импортировать аккаунты из файла", value="import_file"),
            questionary.Choice("🔑 Импортировать по StringSession", value="import_session"),
            questionary.Choice("↩️ Назад", value="back"),
        ],
    ).ask_async()

    if sub_action is None or sub_action == "back":
        return

    if sub_action == "export_file":
        accounts = load_accounts()
        if not accounts:
            console.print("[yellow]Нет аккаунтов для экспорта.[/yellow]")
            return

        selected = await select_accounts_prompt(
            accounts, "Выберите аккаунты для экспорта:"
        )
        if not selected:
            console.print("[yellow]Аккаунты не выбраны.[/yellow]")
            return

        default_path = str(BASE_DIR / "accounts_export.json")
        raw_path = await questionary.text(
            "Путь к файлу для сохранения:",
            default=default_path,
        ).ask_async()
        if not raw_path or not raw_path.strip():
            console.print("[yellow]Отменено.[/yellow]")
            return

        out_path = Path(raw_path.strip().strip('"').strip("'")).expanduser()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            export_accounts_to_file(selected, out_path)
            console.print(
                f"[green]Экспортировано аккаунтов: {len(selected)} -> {out_path}[/green]"
            )
        except Exception as exc:
            console.print(f"[red]Ошибка при экспорте: {exc}[/red]")

    elif sub_action == "import_file":
        raw_path = await questionary.text(
            "Введите путь к JSON-файлу (можно перетащить файл в терминал):"
        ).ask_async()
        if not raw_path or not raw_path.strip():
            console.print("[yellow]Отменено.[/yellow]")
            return

        in_path = Path(raw_path.strip().strip('"').strip("'")).expanduser()
        if not in_path.is_file():
            console.print(f"[red]Файл не найден: {in_path}[/red]")
            return

        try:
            imported, skipped = import_accounts_from_file(in_path)
            console.print(
                f"[green]Импортировано/обновлено аккаунтов: {imported}[/green]"
                + (f" [yellow](пропущено некорректных: {skipped})[/yellow]" if skipped else "")
            )
        except Exception as exc:
            console.print(f"[red]Ошибка при импорте: {exc}[/red]")

    elif sub_action == "import_session":
        session_str = await questionary.text(
            "Вставьте строку Telethon StringSession:"
        ).ask_async()
        if not session_str or not session_str.strip():
            console.print("[yellow]Отменено.[/yellow]")
            return

        await import_account_by_session(api_id, api_hash, session_str, console)


async def main() -> None:
    console.print(
        Panel.fit(
            "[bold cyan]Telegram Reactions Manager[/bold cyan]\n"
            "[dim]Управление аккаунтами и рандомные реакции без подписки[/dim]",
            border_style="cyan",
        )
    )

    creds = await ensure_api_credentials()
    if not creds:
        console.print("[red]Без api_id и api_hash работа невозможна. Выход.[/red]")
        return

    while True:
        creds = await ensure_api_credentials()
        if not creds:
            break
        api_id, api_hash = creds
        accounts = load_accounts()

        console.print(f"\n[dim]Сохранено аккаунтов: {len(accounts)}[/dim]")
        action = await questionary.select(
            "Выберите действие:",
            choices=[
                questionary.Choice("➕ Добавить аккаунт", value="add"),
                questionary.Choice("📢 Выбрать канал", value="channel"),
                questionary.Choice("📌 Выбрать пост", value="post"),
                questionary.Choice("🧹 Убрать / заменить реакции", value="remove_reactions"),
                questionary.Choice("📦 Импорт / экспорт аккаунтов", value="import_export"),
                questionary.Choice("🗑 Удалить аккаунт", value="delete"),
                questionary.Choice("⚙️ Настройки API", value="settings"),
                questionary.Choice("🚪 Выход", value="exit"),
            ],
        ).ask_async()

        if action is None or action == "exit":
            console.print("[cyan]До свидания![/cyan]")
            break
        elif action == "add":
            await add_account_interactive(api_id, api_hash, console)
        elif action == "channel":
            await handle_choose_channel(api_id, api_hash)
        elif action == "post":
            await handle_choose_post(api_id, api_hash)
        elif action == "remove_reactions":
            await handle_remove_reactions(api_id, api_hash)
        elif action == "import_export":
            await handle_import_export(api_id, api_hash)
        elif action == "delete":
            await handle_delete_accounts(api_id, api_hash)
        elif action == "settings":
            await configure_api_menu()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        console.print("\n[yellow]Программа прервана пользователем.[/yellow]")
