# ruff: noqa: RUF001
"""App-local subsequent-answer controls; no model waits or background user-data mutation."""

import re
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import Any
from uuid import UUID

from legal_core.intake_answer_contracts import derive_answer_question
from legal_core.intake_answer_values import literal_service_labels, validate_answer_value
from legal_core.intake_answer_wire import AnswerStatusResponse
from legal_core.pseudonymization import pseudonymize_text
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler,
    TypeHandler,
)

from telegram_gateway import bot
from telegram_gateway.answer_client import AnswerClient
from telegram_gateway.answer_intent import bound_callback, parse_bound_callback
from telegram_gateway.answer_review import review_blocks
from telegram_gateway.case_wizard import (
    LegalCoreApiError,
    parse_date_answer,
    parse_ruble_amount_to_kopecks,
)
from telegram_gateway.dialogue_staging import ENABLED, stage
from telegram_gateway.escalation_workspace import _chunks
from telegram_gateway.factual_safety_intake import SERVICE_SCOPE_KEY, screening_question
from telegram_gateway.guided_case_intake_v2 import next_missing_state, parse_answer
from telegram_gateway.intake_cleanup import (
    finish,
    finish_waiting,
    recover_saved,
    remember_answer,
    remember_saved,
    remember_wait,
)
from telegram_gateway.intake_delivery import recovery_notice, stop, watch
from telegram_gateway.understanding_client import validated_draft

_SELECTED = "answer_interpretation"
_MANUAL = "answer_manual_once"
RETRY_NOTICE = {
    "SERVICES": "Не удалось подтвердить ответ. Отправьте только название услуги ещё раз. "
    "Если название неизвестно, напишите «неизвестно».",
    "EVENT_DATE": "Не удалось подтвердить ответ. Введите дату в формате ДД.ММ.ГГГГ "
    "или напишите «не знаю».",
    "amount": "Не удалось подтвердить ответ. Напишите сумму в рублях цифрами "
    "или нажмите «Не знаю».",
}
_STATES = frozenset({"INCOMING", "SITUATION", "SERVICES", "EVENT", "EVENT_DATE", "CHRONOLOGY",
                     "CLINIC_ACTIONS", "HEALTH", "SAFETY", "ANALYSIS_CLARIFICATION"})
Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, int]]


async def keep_active_draft(update: Update, context: ContextTypes.DEFAULT_TYPE,
                            draft_id: UUID) -> int | None:
    """Reject historical cross-draft controls; /menu explicitly ends selection."""
    if context.bot_data.get(ENABLED) is not True:
        return None
    data = bot._user_data(context)
    active = next((value for key in (
        _SELECTED, "understanding_intake", bot.WIZARD_DATA_KEY,
    ) if isinstance(value := data.get(key), dict)), None)
    if active is None:
        return None
    selected = active.get("draftId", active.get(bot.DRAFT_ID_KEY))
    if not isinstance(selected, str) or selected == str(draft_id):
        return None
    await bot._answer_callback(update)
    await bot._reply(update, "Эта кнопка открывает другой черновик. "
                     "Текущий кейс не изменён. Для смены черновика "
                     "откройте /menu → «Мои черновики».")
    wizard = data.get(bot.WIZARD_DATA_KEY)
    return bot.WizardState[wizard[bot.DRAFT_STATE_KEY]] if isinstance(
        wizard, dict,
    ) else ConversationHandler.END


def _controls(operation: UUID, draft_id: UUID, *, proposed: bool = False,
              simplified: bool = False, pending: bool = False) -> InlineKeyboardMarkup:
    if simplified and pending:
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            "Отменить и выйти в меню", callback_data=bound_callback("menu", operation, draft_id),
        )]])
    actions = ([
        ("✅ Всё верно — сохранить ответ", "accept"), ("Ответить точнее", "edit"),
    ] if proposed else ([
        ("Изменить ответ", "edit"), ("Выбрать вариант кнопкой", "manual"),
    ] if simplified else [
        ("Проверить результат", "refresh"), ("Ответить точнее", "edit"),
        ("Выбрать ответ кнопкой", "manual"),
    ])) + [("← Главное меню", "menu")]
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        label, callback_data=bound_callback(action, operation, draft_id),
    )] for label, action in actions])


async def _draft(core: Any, actor: int, draft_id: UUID) -> dict[str, Any]:
    return validated_draft(await core.get_intake_draft(draft_id, actor), draft_id)


async def _checked(core: Any, actor: int, operation: UUID,
                   draft_id: UUID) -> tuple[AnswerStatusResponse, dict[str, Any]]:
    client = AnswerClient(core, actor)
    draft, status = await _draft(core, actor, draft_id), await client.get(operation)
    binding = status.source or status.acceptance
    if binding is not None:
        if binding.draft_id != draft_id:
            raise ValueError("operation belongs to another draft")
        if status.acceptance is not None and draft["revision"] < (
            status.acceptance.accepted_revision
        ):
            draft = await _draft(core, actor, draft_id)
            if draft["revision"] < status.acceptance.accepted_revision:
                raise ValueError("receipt newer than saved draft")
    else:
        discovered = await client.discover(draft_id)
        if discovered is None or discovered.operation_id != operation:
            # Cancelled operations are intentionally absent from discovery. A bound
            # historical GET alone cannot prove their draft, so fail closed here.
            raise ValueError("operation no longer belongs to current question")
    if status.state in {"PROPOSED", "UNRESOLVED"}:
        await client.proposal_draft(status, draft)
    return status, draft


async def _cancel(client: AnswerClient, operation: UUID) -> None:
    try:
        await client.cancel(operation)
        return
    except LegalCoreApiError:
        pass
    # A lost DELETE response is not cancellation proof; read its durable result.
    if (await client.get(operation)).state != "MANUAL_CONTINUATION":
        raise ValueError("cancellation outcome unknown")


async def _open(update: Update, context: ContextTypes.DEFAULT_TYPE, draft: dict[str, Any],
                *, accepted_revision: int | None = None) -> int:
    actor = bot._actor_id(update)
    if actor is None:
        raise ValueError("actor missing")
    draft_id = UUID(draft["id"])
    scope_enabled = draft.get("routineServiceScopeEnabled") is True
    data = bot._saved_draft_selection(draft_id, draft)
    if accepted_revision is not None and draft["revision"] == accepted_revision:
        # Only a just-accepted snapshot advances automatically. Old receipt replay
        # never changes a later explicit back/edit navigation checkpoint.
        following = next_missing_state(data)
        if following != draft["wizardState"]:
            draft = validated_draft(await bot._legal_core(context).save_intake_draft(
                draft_id, actor, expected_revision=draft["revision"], wizard_state=following,
                draft_data=draft["draftData"],
            ), draft_id)
            data = bot._saved_draft_selection(draft_id, draft)
            if scope_enabled:
                data[SERVICE_SCOPE_KEY] = True
    bot._user_data(context)[bot.WIZARD_DATA_KEY] = data
    state = bot.WizardState[data[bot.DRAFT_STATE_KEY]]
    await bot._prompt_v2_draft(update, state, data, preparation=True)
    return state


async def _show(update: Update, context: ContextTypes.DEFAULT_TYPE, status: AnswerStatusResponse,
                draft: dict[str, Any]) -> int:
    draft_id = UUID(draft["id"])
    data = bot._user_data(context)
    if status.state != "PENDING":
        stop(update, context, _SELECTED)
    if status.state == "ACCEPTED":
        if status.acceptance is None:
            raise ValueError("acceptance receipt missing")
        data.pop(_SELECTED, None)
        await bot._reply(update, "Ответ сохранён. Продолжим с недостающих сведений.")
        return await _open(update, context, draft,
                           accepted_revision=status.acceptance.accepted_revision)
    data[_SELECTED] = {"draftId": str(draft_id), "operationId": str(status.operation_id)}
    if status.state == "MANUAL_CONTINUATION":
        data.pop(_SELECTED, None)
        question = derive_answer_question(draft["draftData"], draft["wizardState"])
        if question and (notice := RETRY_NOTICE.get(
            question.screening_field or question.wizard_state,
        )):
            await bot._reply(update, notice)
        return await _open(update, context, draft)
    if (context.bot_data.get(ENABLED) is True and status.interpretation is not None
            and status.interpretation.has_provisional_facts):
        if update.callback_query is not None:
            actor = bot._actor_id(update)
            if actor is None or status.source is None:
                raise ValueError("current actor and proposal required")
            saved = await stage(AnswerClient(bot._legal_core(context), actor), status, draft,
                                answer=True)
            remember_saved(context, status.operation_id, saved)
            data.pop(_SELECTED, None)
            following = await _open(update, context, saved,
                                    accepted_revision=status.source.draft_revision + 1)
            await finish(update, context, status.operation_id, saved, bot._wizard_data(context))
            return following
        # A fast POST can already contain the proposal. Advance only through a
        # ConversationHandler entry, never mutate its state from a text pre-handler.
        actor = bot._actor_id(update)
        if actor is not None:
            available = watch(
                  update, context, selected_key=_SELECTED, operation=status.operation_id,
                  draft_id=draft_id, client=AnswerClient(bot._legal_core(context), actor),
                  callback=bound_callback("refresh", status.operation_id, draft_id))
            if not available:
                await recovery_notice(update, draft_id)
        return bot.WizardState[draft["wizardState"]]
    available = True
    if status.state == "PENDING":
        pages = ["Обрабатываю ответ. Ничего нажимать не нужно — подождите. "
                 "Следующий вопрос или итоговая карточка появится автоматически."]
        actor = bot._actor_id(update)
        if actor is not None:
            available = watch(
                  update, context, selected_key=_SELECTED, operation=status.operation_id,
                  draft_id=draft_id, client=AnswerClient(bot._legal_core(context), actor),
                  callback=bound_callback("refresh", status.operation_id, draft_id))
    else:
        pages = list(_chunks(review_blocks(status, draft["draftData"])))
    for index, text in enumerate(pages):
        sent = await bot._reply(update, text, reply_markup=_controls(
            status.operation_id, draft_id, proposed=status.state == "PROPOSED",
            simplified=context.bot_data.get(ENABLED) is True,
            pending=status.state == "PENDING",
        ) if index == len(pages) - 1 else None)
        if status.state == "PENDING":
            remember_wait(update, context, status.operation_id, draft, sent)
        elif index == len(pages) - 1:
            await finish_waiting(update, context, status.operation_id, sent)
    if not available:
        await recovery_notice(update, draft_id)
    return bot.WizardState[draft["wizardState"]]


async def controls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    callback, actor = await bot._answer_callback(update), bot._actor_id(update)
    operation = draft_id = None
    try:
        if callback is None or actor is None:
            raise ValueError("actor or selector missing")
        action, operation, draft_id = parse_bound_callback(callback)
        core, client = bot._legal_core(context), AnswerClient(bot._legal_core(context), actor)
        status, draft = await _checked(core, actor, operation, draft_id)
        if action == "accept":
            if status.state == "PROPOSED":
                draft = await client.accept(status)
                status = await client.get(operation)
            if status.state != "ACCEPTED":
                raise ValueError("no confirmable answer")
            return await _show(update, context, status, draft)
        if action == "refresh":
            return await _show(update, context, status, draft)
        if status.state != "ACCEPTED":
            await _cancel(client, operation)
        elif action not in {"menu", "manual"}:
            raise ValueError("confirmed answer cannot be cancelled")
        data = bot._user_data(context)
        stop(update, context, _SELECTED)
        data.pop(_SELECTED, None)
        data.pop(_MANUAL, None)
        if action == "menu":
            bot._clear_wizard(context)
            await bot.menu(update, context)
            return ConversationHandler.END
        if action == "manual":
            data[_MANUAL] = {"draftId": str(draft_id), "revision": draft["revision"]}
        await bot._reply(update, "Разбор остановлен; сохранённые ответы не изменены. "
                         "Выберите вариант в анкете." if action == "manual" else
                         "Разбор остановлен. Напишите ответ на текущий вопрос заново.")
        return await _open(update, context, draft)
    except (ValueError, KeyError, TypeError, LegalCoreApiError):
        if operation is not None and draft_id is not None:
            from telegram_gateway.answer_recovery import recover_current

            try:
                recovered = await recover_current(update, context, action=action,
                                                   operation=operation, draft_id=draft_id)
            except (ValueError, KeyError, TypeError, LegalCoreApiError):
                recovered = None
            if recovered is not None:
                return recovered
        rows = [[InlineKeyboardButton("Открыть текущий черновик",
                                      callback_data=f"case:draft:{draft_id}")]] if (
            draft_id is not None
        ) else []
        rows.append([InlineKeyboardButton("← Главное меню", callback_data="menu")])
        await bot._reply(update, "Не удалось обновить шаг. Сведения остаются в черновике. "
                         "Откройте текущий черновик — продолжим с сохранённых сведений.",
                         reply_markup=InlineKeyboardMarkup(rows))
        return ConversationHandler.END


async def route_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Short authoritative reads; no poll loop and no waiting for a model result."""
    data = bot._user_data(context)
    callback = update.callback_query.data if update.callback_query is not None else None
    if isinstance(callback, str) and callback.startswith(
        ("answer:", "case:draft:", "analysis:pdf:", "esc:pdf:", "history:pdf:"),
    ):
        return
    wizard = data.get(bot.WIZARD_DATA_KEY)
    selected = data.get(_SELECTED)
    if not isinstance(selected, dict) and not (
        isinstance(wizard, dict) and wizard.get("intakeVersion") == 2
    ):
        return
    factual = isinstance(wizard, dict) and wizard.get(bot.DRAFT_STATE_KEY) in _STATES
    text = bot._message_text(update) if update.callback_query is None else ""
    interpret = bool(factual and text and not text.startswith("/"))
    if not interpret and not isinstance(callback, str) and not text.startswith("/"):
        return
    identity = selected if isinstance(selected, dict) else wizard
    if not isinstance(identity, dict):
        return
    actor = bot._actor_id(update)
    recovery_draft_id = None
    try:
        if actor is None:
            raise ValueError("actor missing")
        draft_id = UUID(identity.get("draftId", identity.get(bot.DRAFT_ID_KEY)))
        core, client = bot._legal_core(context), AnswerClient(bot._legal_core(context), actor)
        status = await client.discover(draft_id)
        if not interpret:
            if status is not None:
                await _cancel(client, status.operation_id)
            data.pop(_SELECTED, None)
            stop(update, context, _SELECTED)
            data.pop(_MANUAL, None)
            return
        remote = await _draft(core, actor, draft_id)
        recovery_draft_id = draft_id
        if not isinstance(wizard, dict):
            raise ValueError("current question missing")
        local_state = wizard[bot.DRAFT_STATE_KEY]
        simplified = context.bot_data.get(ENABLED) is True
        literal_date = False
        valid_literal = False
        if simplified and local_state == "EVENT_DATE":
            literal_date = bool(re.fullmatch(
                r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2}", text.strip(),
            )) or parse_date_answer(text) == {"date": None, "precision": "UNKNOWN"}
            if literal_date:
                with suppress(ValueError):
                    parse_answer("eventDate", text)
                    valid_literal = True
        pending = screening_question(remote["draftData"]) if local_state == "SAFETY" else None
        literal_amount = (
            simplified and pending is not None and pending[0] == "amount"
            and bool(re.fullmatch(r"[0-9]+(?: [0-9]{3})*(?:[.,][0-9]+)?", text.strip()))
        )
        if literal_amount:
            valid_literal = parse_ruble_amount_to_kopecks(text) is not None
        can_replace_literal = (
            valid_literal and remote["wizardState"] == local_state
            and remote["revision"] == wizard.get(bot.DRAFT_REVISION_KEY)
            and wizard.get(bot.DRAFT_ID_KEY) == str(draft_id)
        )
        service_labels = literal_service_labels(text) if local_state == "SERVICES" else None
        formatted_services = (
            remote["wizardState"] == "SERVICES" and service_labels is not None
            and remote["revision"] == wizard.get(bot.DRAFT_REVISION_KEY)
        )
        if formatted_services:
            try:
                parse_answer("affectedServices", text)
                if pseudonymize_text(text).changed:
                    raise ValueError("Уберите ФИО, контакты и другие персональные данные "
                                     "из ответа.")
            except ValueError as exc:
                await bot._reply_draft_controls(update, wizard, str(exc),
                                                reply_markup=bot._v2_keyboard([]))
                raise ApplicationHandlerStop from None
        if ((formatted_services or can_replace_literal) and status is not None
                and status.state == "UNRESOLVED"
                and status.interpretation is not None
                and not status.interpretation.has_provisional_facts):
            await client.proposal_draft(status, remote)
            await _cancel(client, status.operation_id)
            stop(update, context, _SELECTED)
            data.pop(_SELECTED, None)
            status = None
        if status is not None:
            await bot._reply(update, "Предыдущий ответ ещё ожидает проверки. "
                             "Новый ответ пока не сохранён. Чтобы заменить его, "
                             "нажмите «Ответить точнее».")
            await _show(update, context, status, remote)
            raise ApplicationHandlerStop
        if remote["revision"] != wizard.get(bot.DRAFT_REVISION_KEY):
            await _open(update, context, remote)
            raise ApplicationHandlerStop
        if remote["wizardState"] != local_state:
            if next_missing_state(bot._saved_draft_selection(draft_id, remote)) != local_state:
                raise ValueError("stale question")
            remote = validated_draft(await core.save_intake_draft(
                draft_id, actor, expected_revision=remote["revision"], wizard_state=local_state,
                draft_data=remote["draftData"],
            ), draft_id)
            wizard.update(bot._saved_draft_selection(draft_id, remote))
        manual = data.get(_MANUAL)
        if manual == {"draftId": str(draft_id), "revision": remote["revision"]}:
            if local_state not in {
                "SERVICES", "EVENT", "EVENT_DATE", "SAFETY", "ANALYSIS_CLARIFICATION",
            }:
                await bot._reply(update, "В ручном режиме выберите вариант кнопкой под вопросом.")
                raise ApplicationHandlerStop
            return  # ordinary button/date/text parser; no model source or automatic UNKNOWN
        data.pop(_MANUAL, None)
        question = derive_answer_question(remote["draftData"], remote["wizardState"])
        if question is None:
            raise ValueError("no current factual question")
        if literal_date or (literal_amount and question.screening_field == "amount"):
            if wizard.get(bot.DRAFT_ID_KEY) != str(draft_id):
                raise ValueError("literal answer belongs to another draft")
            stop(update, context, _SELECTED)
            data.pop(_SELECTED, None)
            return  # ordinary conversation validates and saves with the draft revision
        if context.bot_data.get(ENABLED) is True and service_labels is not None and ";" not in text:
            if wizard.get(bot.DRAFT_ID_KEY) != str(draft_id):
                raise ValueError("service question belongs to another draft")
            try:
                validate_answer_value(question, service_labels, text, remote["draftData"])
            except ValueError:
                await bot._reply_draft_controls(
                    update, wizard, "Укажите только название услуги без ссылок "
                    "и персональных данных.", reply_markup=bot._v2_keyboard([]),
                )
                raise ApplicationHandlerStop from None
            stop(update, context, _SELECTED)
            data.pop(_SELECTED, None)
            # The ordinary conversation saves the exact label with the draft revision.
            return
        status = await client.start(draft_id, remote["revision"], text)
        remember_answer(update, context, status.operation_id, remote, wizard)
        await _show(update, context, status, remote)
    except (ValueError, KeyError, TypeError, LegalCoreApiError):
        await bot._reply(update, "Не удалось проверить, сохранён ли ответ. "
                         "Откройте текущий черновик, чтобы продолжить с сохранённых сведений.",
                         reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                             "Открыть текущий черновик",
                             callback_data=f"case:draft:{recovery_draft_id}",
                         )]]) if recovery_draft_id is not None else None)
    raise ApplicationHandlerStop


def _resume_handler(
    original: Callable[[Update, Any], Coroutine[Any, Any, object]],
) -> Handler:
    async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        actor, query = bot._actor_id(update), update.callback_query
        try:
            if actor is None or query is None or not isinstance(query.data, str):
                raise ValueError("actor missing")
            draft_id = UUID(query.data.removeprefix("case:draft:"))
            kept = await keep_active_draft(update, context, draft_id)
            if kept is not None:
                return kept
            remote = await bot._legal_core(context).get_intake_draft(draft_id, actor)
            fields = remote.get("draftData")
            if isinstance(fields, dict) and "intakeVersion" not in fields:
                # Core already authorized this exact read. Validate its legacy
                # identity/state before leaving the new V2-only consumers.
                bot._saved_draft_selection(draft_id, remote, is_v2=False)
                return await bot.resume_intake_draft(update, context, preparation=False)
            client = AnswerClient(bot._legal_core(context), actor)
            status = await client.discover(draft_id)
            if status is not None:
                await bot._answer_callback(update)
                status, draft = await _checked(
                    bot._legal_core(context), actor, status.operation_id, draft_id,
                )
                bot._user_data(context)[bot.WIZARD_DATA_KEY] = (
                    bot._saved_draft_selection(draft_id, draft)
                )
                return await _show(update, context, status, draft)
        except (ValueError, KeyError, TypeError, LegalCoreApiError):
            await bot._reply(update, "Черновик или разбор сейчас недоступен. "
                             "Обновите список через /menu.")
            return ConversationHandler.END
        state = await original(update, context)
        if not isinstance(state, int):
            raise ValueError("intake resume returned no conversation state")
        if state != ConversationHandler.END:
            # original() reauthorizes/reloads: bind cleanup to what was actually
            # rendered, never to the earlier discovery read across that await.
            wizard = bot._wizard_data(context)
            rendered = {"id": wizard.get(bot.DRAFT_ID_KEY),
                        "revision": wizard.get(bot.DRAFT_REVISION_KEY),
                        "draftData": bot._draft_payload(wizard)}
            await recover_saved(update, context, rendered, wizard)
        return state

    return resume


def install_answer_interpretation(application: bot.TelegramApplication) -> None:
    """Explicit opt-in factory hook, keeping the default production composition unchanged."""
    for handlers in application.handlers.values():
        for conversation in handlers:
            if isinstance(conversation, ConversationHandler) and conversation.name == (
                "administrator-case-intake-v1"
            ):
                for entry in conversation.entry_points:
                    pattern = getattr(entry, "pattern", None)
                    if pattern is not None and pattern.pattern.startswith("^case:draft:"):
                        entry.callback = _resume_handler(entry.callback)
                conversation.entry_points.insert(
                    0, CallbackQueryHandler(controls, pattern=r"^answer:"),
                )
                application.add_handler(TypeHandler(Update, route_input), group=-94)
                return
    raise RuntimeError("durable clinic intake conversation is missing")
