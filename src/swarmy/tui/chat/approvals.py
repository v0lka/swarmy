"""The pinned HITL approval card over the chat input (arch §10.3, t634).

The card is the operator's decision surface. Pinned above the chat input,
it shows the **head of the FIFO** — ``approval 1 of N pending`` — with the
tool and its key argument, the gate origin (profile / module / judge /
mode), the active rule/profile, the request id and the sanitized
``args_digest`` (masked through §6.8, collapsed, expands on click), plus
the ``Approve`` / ``Edit`` / ``Reject`` buttons. ``Edit`` reveals an inline
JSON ``TextArea`` prefilled with the head's arguments and ``Save edit`` /
``Cancel``: the JSON object is validated before anything leaves the card —
invalid input keeps the card and shows the error line; valid input posts the
``edit`` decision with the edited arguments. A digest that does not parse
back into the argument object (cut by the §6.8 context budget) refuses
``Edit`` — the args block title says so and the error line explains — so a
save can never replace the gated call's arguments with a partial set (ASI09).

The digest the card reads is the session sanitizer's **operator-facing**
projection: masking, budget and normalization like every §6.8 digest, but
without the untrusted wrapper (a model-context device; the digest never
reaches a model), so it parses as JSON and its key argument headlines the
title.

A decision leaves as :class:`ApprovalCard.DecisionRequested` carrying an
:class:`ApprovalDecision` (the UI boundary model, D9). The app serves it
through ``SessionView.submit_decision`` — the seam the modal used before
(F-21 stale-guard and degraded paths unchanged): the card is modal for the
operator only, never for the swarm (arch §7.3). Once the request is served
the next head takes the card; an empty queue hides it.

Re-entrancy (F-21): posting a decision makes the card **busy** — every
button is disabled and further presses are ignored — until the app
:meth:`ApprovalCard.settle`\\ s it after the submit finished, so a key
repeat or a click racing the message pump cannot submit the same request
twice. A failed submit settles the same card for a retry; a served one is
replaced by the next head (or hidden) in the same repaint.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Collapsible, Static, TextArea
from textual.widgets.collapsible import CollapsibleTitle

from swarmy.tui.chat.transcript import key_arg
from swarmy.tui.state import ApprovalChoice
from swarmy.tui.theme import WARNING

if TYPE_CHECKING:
    from textual.app import ComposeResult

    from swarmy.tui.state import ApprovalItem, SessionView, TuiState


def editable_args(digest: str) -> dict[str, object] | None:
    """The digest parsed back into the tool arguments, or ``None`` when it cannot be.

    The session sanitizer projects the arguments as deterministic JSON
    without the §6.8 wrapper (an operator-facing digest), so a digest inside
    the projector budget parses as the argument object. ``None`` covers what
    does not round-trip: a digest cut by the byte budget (``[truncated N
    bytes]``), the non-JSON serialization fallback, a non-object. Saving an
    edit over such a digest would replace the gated call's arguments with
    the operator's partial text (ASI09 — a silent argument drop), so the
    card refuses ``Edit`` for it and the operator approves or rejects as is.
    """
    try:
        parsed: object = json.loads(digest)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): value for key, value in parsed.items()}


def _pretty_args(digest: str) -> str:
    """The digest as readable JSON (the raw text when it is not one — truncation)."""
    args = editable_args(digest)
    if args is None:
        return digest
    return json.dumps(args, indent=2)


#: The args block title while the digest parses back as the arguments.
ARGS_TITLE: Final[str] = "args (sanitized)"

#: The args block title while it does not: the digest was cut by the context
#: budget, so an edit could not carry the whole argument set.
ARGS_TITLE_TRUNCATED: Final[str] = "args (sanitized · cut by the context budget — edit unavailable)"

#: The error line when ``Edit`` is asked for a digest that does not round-trip.
EDIT_REFUSED: Final[str] = (
    "edit unavailable: the sanitized argument digest is not a complete JSON object "
    "(cut by the context budget) — an edit would drop arguments; approve or reject instead"
)


def _is_json_value(value: object) -> bool:
    """Whether ``value`` is a JSON-shaped scalar or nested value (recursive).

    The recursive JSON shape mirrors :data:`swarmy.events.models.JsonValue`
    (Issue #45: gated calls routinely hold nested arguments — ``http_post``'s
    ``headers`` dict, ``evidence_refs`` lists). A plain recursive alias can
    be used in annotations only; pydantic cannot resolve it (schema
    generation recurses forever), so the shape is enforced by this explicit
    check — values stay PLAIN json.loads output because edited arguments
    ride the L0 resume payload as real tool arguments.
    """
    stack: list[object] = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, (str, bool, int, float)):
            continue
        if isinstance(item, list):
            stack.extend(item)
            continue
        if isinstance(item, dict):
            stack.extend(item.values())
            continue
        return False
    return True


class ApprovalDecision(BaseModel):
    """One operator decision leaving the card (UI boundary model, D9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    decision: ApprovalChoice
    edited_args: dict[str, object] | None = None

    @field_validator("edited_args")
    @classmethod
    def _edited_args_are_json(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        """Enforce the recursive JSON shape on every edited argument."""
        if value is not None and not all(_is_json_value(item) for item in value.values()):
            raise ValueError("edited args must be JSON values (scalars, lists, objects)")
        return value


class ApprovalCard(Vertical):
    """The pinned decision card: the FIFO head with approve / edit / reject."""

    DEFAULT_CSS = """
    ApprovalCard {
        height: auto;
        max-height: 18;
        padding: 0 1;
        border: round $warning;
        border-title-align: left;
        border-title-color: $warning;
        border-title-style: bold;
    }
    ApprovalCard.-busy {
        border: round $border;
        border-title-color: $text-muted;
    }
    ApprovalCard:focus-within {
        border: round $focused;
    }
    ApprovalCard #approval-details {
        margin-bottom: 0;
    }
    ApprovalCard #approval-args {
        margin-bottom: 0;
    }
    ApprovalCard #approval-args-body {
        max-height: 10;
    }
    ApprovalCard #approval-buttons {
        height: auto;
    }
    /* The three decisions share the row: on a third-width chat column three
       content-sized buttons clipped the last one (Reject) at the edge. */
    ApprovalCard #approval-buttons > Button {
        width: 1fr;
        min-width: 8;
        margin-right: 1;
    }
    ApprovalCard #approval-edit-area {
        height: auto;
        display: none;
    }
    ApprovalCard #approval-edit-area.-open {
        display: block;
    }
    ApprovalCard #approval-edit-args {
        height: 6;
    }
    ApprovalCard #approval-edit-buttons {
        height: auto;
    }
    ApprovalCard #approval-edit-buttons > Button {
        margin-right: 1;
    }
    ApprovalCard #approval-error {
        color: $error;
        display: none;
    }
    ApprovalCard #approval-error.-shown {
        display: block;
    }
    """

    class DecisionRequested(Message):
        """The operator decided on the shown request; the app serves it."""

        def __init__(self, decision: ApprovalDecision) -> None:
            """Carry the decision up to the app."""
            super().__init__()
            self.decision = decision

    def __init__(self, widget_id: str) -> None:
        """Start hidden: the card appears with the first pending request."""
        super().__init__(id=widget_id)
        #: The FIFO head on screen (``None`` while the queue is empty).
        self.item: ApprovalItem | None = None
        #: The queue length behind the head (the ``1 of N pending`` counter).
        self.count: int = 0
        #: The head's digest parsed back into arguments — the ``Edit`` prefill.
        #: ``None`` while no head is shown, and for a digest that does not
        #: round-trip (budget-truncated): ``Edit`` is then refused (ASI09).
        self._editable_args: dict[str, object] | None = None
        self._busy_for: str | None = None
        #: Whether the focus sat inside the card when it went busy: disabling
        #: the focused button makes Textual drop the focus, so the card
        #: remembers it — ``settle`` puts it back (retry), or the app parks
        #: it on the chat input when the card hides (served).
        self._focus_inside: bool = False
        self.display = False

    def compose(self) -> ComposeResult:
        """Headline details, the collapsed args, the buttons, the hidden edit form.

        The error line sits outside the edit form: it carries both the
        form's validation errors and the ``Edit`` refusal (a digest that does
        not round-trip), so it must be showable with the form closed.
        """
        yield Static("", id="approval-details", markup=False)
        yield Collapsible(
            Static("", id="approval-args-body", markup=False),
            title=ARGS_TITLE,
            collapsed=True,
            collapsed_symbol="▸",
            expanded_symbol="▾",
            id="approval-args",
        )
        with Horizontal(id="approval-buttons"):
            yield Button("Approve", id="btn-approve", variant="success")
            yield Button("Edit", id="btn-edit", variant="warning")
            yield Button("Reject", id="btn-reject", variant="error")
        yield Static("", id="approval-error", markup=False)
        with Vertical(id="approval-edit-area"):
            yield TextArea("", id="approval-edit-args")
            with Horizontal(id="approval-edit-buttons"):
                yield Button("Save edit", id="btn-edit-save", variant="primary")
                yield Button("Cancel", id="btn-cancel")

    def on_mount(self) -> None:
        """Take the args toggle out of the focus chain (see :meth:`_disarm_args_title`)."""
        self.call_after_refresh(self._disarm_args_title)

    def _disarm_args_title(self) -> None:
        """Keep the Approve button the card's first focusable child.

        Textual's ``CollapsibleTitle`` is focusable by default; left alone it
        would be the landing target of ``enter`` on the Approvals tab (t46:
        the card's first focusable child) and the next Enter would expand the
        args instead of deciding. The toggle stays a click target.
        """
        self.query_one(CollapsibleTitle).can_focus = False

    # ---- interaction ----

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Dispatch the pressed button; a busy card takes no further input (F-21)."""
        button_id = event.button.id or ""
        if button_id == "btn-approve":
            self._post_decide("approve")
        elif button_id == "btn-reject":
            self._post_decide("reject")
        elif button_id == "btn-edit":
            self._show_edit_form()
        elif button_id == "btn-edit-save":
            self._submit_edit()
        elif button_id == "btn-cancel":
            self._hide_edit()

    @property
    def busy(self) -> bool:
        """Whether a decision for the shown request is in flight (F-21)."""
        return self._busy_for is not None

    @property
    def head_request_id(self) -> str | None:
        """The request id on screen (``None`` while hidden)."""
        return self.item.request_id if self.item is not None else None

    @property
    def focus_inside(self) -> bool:
        """Whether the focus sat on the card when it went busy (until settled).

        Disabling the focused button makes Textual drop the focus at once,
        so this is the only memory of it: the app parks a hidden card's focus
        on the chat input (``_park_card_focus``) and :meth:`settle` puts a
        still-shown card's focus back on Approve.
        """
        return self._focus_inside

    def settle(self) -> None:
        """The app finished serving the posted decision: the card takes input again.

        Called before the post-decision repaint, so a served request is
        replaced by the next head (or the card hides) in the same pass and no
        keystroke can address the resolved request; a failed submit finds the
        same card enabled for a retry. A card that held the focus when it went
        busy and is still shown gets it back on Approve (Textual drops the
        focus of a widget the moment it is disabled); a hidden one leaves the
        parking to the app (:attr:`focus_inside`).
        """
        self._busy_for = None
        self._set_busy(False)
        if self._focus_inside and self.item is not None and self.display:
            self.query_one("#btn-approve", Button).focus()
        self._focus_inside = False

    def _focus_in_self(self) -> bool:
        """Whether the focused widget sits inside the card."""
        focused = self.app.focused
        return focused is not None and self in focused.ancestors_with_self

    # ---- rendering ----

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Sync the card with the FIFO head: show it, or hide on an empty queue.

        An unchanged head keeps the operator's edit form and busy state
        untouched (the worker repaints ~10x/s); only the counter follows a
        queue that grew behind the head. A new head resets everything.
        """
        items = state.approvals
        if not items:
            self._hide()
            return
        head = items[0]
        self.count = len(items)
        if self.item is None or self.item.request_id != head.request_id:
            self.item = head
            self._busy_for = None
            self._paint(head, view)
            self._set_busy(False)
        else:
            self.item = head
            self.border_title = self._title(head, view)
        self.display = True

    def _hide(self) -> None:
        """Hide the card and forget the head (the focus is parked by the app)."""
        self.item = None
        self.count = 0
        self._busy_for = None
        self.display = False

    def _paint(self, item: ApprovalItem, view: SessionView) -> None:
        """Paint one new head: title, details, collapsed args, a closed edit form."""
        self.border_title = self._title(item, view)
        self.query_one("#approval-details", Static).update(self._details(item, view))
        self._editable_args = editable_args(item.args_digest)
        self.query_one("#approval-args", Collapsible).title = (
            ARGS_TITLE if self._editable_args is not None else ARGS_TITLE_TRUNCATED
        )
        self.query_one("#approval-args-body", Static).update(
            view.display(_pretty_args(item.args_digest))
        )
        self.query_one("#approval-args", Collapsible).collapsed = True
        self._hide_edit()

    def _title(self, item: ApprovalItem, view: SessionView) -> Text:
        """The border title: the tool first, then the FIFO position and the key argument.

        The chat column is a third of the terminal, so the tool name leads —
        the counter and the key argument follow and may clip on a narrow
        column, never the name of what is being approved.
        """
        text = Text()
        text.append("⏸ ", style=f"bold {WARNING}")
        text.append_text(view.display(item.tool))
        text.append(f" · approval 1 of {self.count} pending", style="bold")
        headline = key_arg(item.args_digest, item.tool)
        if headline:
            text.append(" · ")
            text.append_text(view.display(headline))
        return text

    @staticmethod
    def _details(item: ApprovalItem, view: SessionView) -> Text:
        """The gate origin, the rule/profile and the request id (masked §6.8)."""
        text = Text()
        text.append("gate ", style="bold")
        text.append_text(view.display(item.origin))
        text.append("    rule/profile ", style="bold")
        text.append_text(view.display(item.rule_or_profile))
        text.append("    request ", style="bold")
        text.append(item.request_id, style="dim")
        return text

    def _set_busy(self, busy: bool) -> None:
        """Disable (or re-enable) every button and dim the chrome while busy.

        Going busy remembers whether the focus sat on the card: disabling the
        focused button makes Textual drop it (see :meth:`settle`).
        """
        if busy:
            self._focus_inside = self._focus_in_self()
        self.set_class(busy, "-busy")
        for button in self.query(Button):
            button.disabled = busy

    # ---- decisions ----

    def _post_decide(self, decision: ApprovalChoice) -> None:
        """Approve / reject the shown head."""
        if self.item is None:
            return
        self._post(ApprovalDecision(request_id=self.item.request_id, decision=decision))

    def _post(self, decision: ApprovalDecision) -> None:
        """Post one decision and go busy until the app settles the card (F-21)."""
        if self.item is None or self._busy_for is not None:
            return
        if decision.request_id != self.item.request_id:
            return
        self._busy_for = decision.request_id
        self._set_busy(True)
        self.post_message(self.DecisionRequested(decision))

    def _show_edit_form(self) -> None:
        """Reveal the JSON form prefilled with the head's arguments.

        Refused — the form stays closed, the error line explains — when the
        digest does not round-trip into the argument object (a digest cut by
        the context budget): a ``{}`` prefill would make the operator's typed
        text the *whole* argument set on save, silently dropping the rest
        (ASI09). Approve and reject stay available for that request.
        """
        if self.item is None or self._busy_for is not None:
            return
        if self._editable_args is None:
            self.query_one("#approval-args", Collapsible).collapsed = True
            self._set_error(EDIT_REFUSED)
            return
        self.query_one("#approval-args", Collapsible).collapsed = True
        self.query_one("#approval-edit-area").add_class("-open")
        editor = self.query_one("#approval-edit-args", TextArea)
        editor.text = json.dumps(self._editable_args, indent=2)
        self._set_error("")
        editor.focus()

    def _hide_edit(self) -> None:
        """Close the JSON form; a focus left inside it returns to Approve."""
        area = self.query_one("#approval-edit-area")
        area.remove_class("-open")
        self._set_error("")
        focused = self.app.focused
        if focused is not None and area in focused.ancestors_with_self:
            self.query_one("#btn-approve", Button).focus()

    def _submit_edit(self) -> None:
        """Validate the edited JSON object; invalid input keeps the card (and the form)."""
        editor = self.query_one("#approval-edit-args", TextArea)
        try:
            parsed: object = json.loads(editor.text)
        except json.JSONDecodeError as exc:
            self._set_error(f"edited args are not valid JSON: {exc.msg}")
            return
        if not isinstance(parsed, dict):
            self._set_error("edited args must be a JSON object of tool arguments")
            return
        if self.item is None or self._busy_for is not None:
            return
        try:
            decision = ApprovalDecision(
                request_id=self.item.request_id,
                decision="edit",
                edited_args={str(key): value for key, value in parsed.items()},
            )
        except ValidationError:  # pragma: no cover - defensive: JSON fits JsonValue
            self._set_error("edited args failed decision validation")
            return
        self._post(decision)

    def _set_error(self, message: str) -> None:
        """Render the validation error line (empty clears and hides it)."""
        error = self.query_one("#approval-error", Static)
        error.update(Text(message, style="error") if message else "")
        error.set_class(bool(message), "-shown")
