"""The chat transcript package (arch §10.1/§10.2): projection + rendering.

``transcript`` projects the inspected agent's checkpointed thread into
:class:`ChatEntry` rows and renders them incrementally in a
:class:`Transcript` container; the chat panel (``tui/panels/chat.py``) owns
the target selection and feeds it from the ``TuiState`` thread cache.
``approvals`` is the pinned HITL decision card over the input (arch §10.3):
the FIFO head with approve / reject / edit, served by the app through
``SessionView.submit_decision``. ``agents`` is the strip of transcript
sources above the chat: the orchestrator, then every delegation chip.
``input`` is the composer under the transcript: a multi-line ``TextArea``
whose ``enter`` sends to the orchestrator — or, with a delegation chip
selected, nudges it.
"""

from swarmy.tui.chat.agents import AgentChipView, AgentSelected, AgentStrip, chip_markup
from swarmy.tui.chat.approvals import ApprovalCard, ApprovalDecision
from swarmy.tui.chat.input import CHAT_INPUT_ID, ChatInput
from swarmy.tui.chat.transcript import (
    RESULT_BUDGET,
    TAIL_WINDOW,
    ChatEntry,
    ChatEntryView,
    ChatRole,
    DisplayParts,
    InspectAgentRequested,
    ThreadProjector,
    ToolCallView,
    Transcript,
    delegation_views,
    format_duration,
    http_status,
    key_arg,
    operator_texts,
    size_label,
)

__all__ = [
    "CHAT_INPUT_ID",
    "RESULT_BUDGET",
    "TAIL_WINDOW",
    "AgentChipView",
    "AgentSelected",
    "AgentStrip",
    "ApprovalCard",
    "ApprovalDecision",
    "ChatEntry",
    "ChatEntryView",
    "ChatInput",
    "ChatRole",
    "DisplayParts",
    "InspectAgentRequested",
    "ThreadProjector",
    "ToolCallView",
    "Transcript",
    "chip_markup",
    "delegation_views",
    "format_duration",
    "http_status",
    "key_arg",
    "operator_texts",
    "size_label",
]
