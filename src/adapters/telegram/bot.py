from __future__ import annotations

from src.application.bot.approval_ui import TeleBotApprovalUIMixin
from src.application.bot.approvals import TeleBotApprovalsMixin
from src.application.bot.callbacks import TeleBotCallbacksMixin
from src.application.bot.commit_ops import TeleBotCommitOpsMixin
from src.application.bot.commands import TeleBotCommandsMixin
from src.application.bot.core import TeleBotCoreMixin
from src.application.bot.error_ui import TeleBotErrorUIMixin
from src.application.bot.live import TeleBotLiveMixin
from src.application.bot.media import TeleBotMediaMixin
from src.application.bot.model_ui import TeleBotModelUIMixin
from src.application.bot.panel_ui import TeleBotPanelUIMixin
from src.application.bot.queue_ui import TeleBotQueueUIMixin
from src.application.bot.resume_ui import TeleBotResumeUIMixin
from src.application.bot.session_meta import TeleBotSessionMetaMixin
from src.application.bot.turns import TeleBotTurnsMixin


class TeleCodexBot(
    TeleBotCoreMixin,
    TeleBotSessionMetaMixin,
    TeleBotQueueUIMixin,
    TeleBotErrorUIMixin,
    TeleBotCommitOpsMixin,
    TeleBotCommandsMixin,
    TeleBotCallbacksMixin,
    TeleBotApprovalUIMixin,
    TeleBotResumeUIMixin,
    TeleBotModelUIMixin,
    TeleBotPanelUIMixin,
    TeleBotLiveMixin,
    TeleBotTurnsMixin,
    TeleBotMediaMixin,
    TeleBotApprovalsMixin,
):
    pass
