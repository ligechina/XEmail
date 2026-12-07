# Copyright (c) 2026 Peking University & Beijing Siliconheart Technology Co., Ltd.
# XEmail is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, EmailStr, Field


class EmailSettings(BaseModel):
    sender_email: EmailStr
    sender_password: str = Field(..., min_length=1)
    receiver_email: EmailStr
    smtp_host: str
    smtp_port: int = 465
    smtp_use_ssl: bool = True
    smtp_use_starttls: bool = False
    imap_host: str
    imap_port: int = 993
    imap_use_ssl: bool = True
    imap_send_id: bool = True
    imap_id_name: str = "XEmail"
    imap_id_version: str = "0.1.0"
    imap_id_vendor: str = "XEmail"
    imap_id_support_email: EmailStr = "support@example.com"
    # Free-form signature appended to the body of new emails and replies
    # (not draft edits — drafts already carry whatever the user saved).
    # Empty by default; per-account so each mailbox can have its own.
    signature: str = Field(default="", max_length=2000)


class Attachment(BaseModel):
    filename: str
    content_type: str = "application/octet-stream"
    size: int = 0


class SendEmailRequest(BaseModel):
    # Free-form, comma-separated address list to support Reply-All-style
    # multi-recipient sends. Pydantic's EmailStr only validates a single
    # address; we parse + validate per-address in the route. Each of `to`,
    # `cc`, `bcc` accepts the same format ("Name <addr>, addr2, …").
    # Bcc is honored at SMTP RCPT-TO level but the Bcc header is NOT
    # written into the message, so To/Cc recipients can't see Bcc'd
    # addresses — standard mail-client semantics.
    to: str
    cc: str = ""
    bcc: str = ""
    subject: str = Field(default="")
    body: str = Field(default="")
    draft_id: Optional[str] = None
    attach_from_inbox_id: Optional[str] = None
    reply_to_inbox_id: Optional[str] = None
    # Set when this send is a forward of an inbox email; the original gets
    # `forwarded=True` so list views can mark it.
    forward_of_inbox_id: Optional[str] = None
    # When True, the server explodes To/Cc/Bcc into individual sends —
    # one message per unique recipient, each seeing only itself in the
    # To field (Cc/Bcc empty). Cc'd and Bcc'd addresses get their own
    # copy too (with themselves in To). Useful for group notifications
    # where recipients shouldn't see who else received the message.
    send_independently: bool = False


class EmailRecord(BaseModel):
    id: str
    account_id: str = ""
    message_id: str
    from_email: str
    to_email: str
    cc_email: str = ""
    # Raw decoded From / To / Cc headers (display name + address, comma-
    # joined for multi-recipient cases). These preserve the full recipient
    # list that the legacy `to_email` / `from_email` fields lose because
    # `parseaddr` only returns one address. Populated for emails fetched
    # after this feature shipped; older records leave these empty and the
    # frontend falls back to the singleton fields.
    from_raw: str = ""
    to_raw: str = ""
    cc_raw: str = ""
    subject: str
    body: str
    body_html: Optional[str] = None
    # List endpoint sets this to True/False without sending body_html itself,
    # so the client knows whether to offer the HTML tab (and trigger a
    # follow-up /body fetch). None on stored records — list serialization
    # derives it from body_html at read time.
    has_html: Optional[bool] = None
    received_at: str
    category: str
    attachments: List[Attachment] = Field(default_factory=list)
    read: bool = False
    replied: bool = False
    # Manually forwarded (via 转发) or auto-forwarded by a folder rule.
    forwarded: bool = False
    pinned: bool = False
    important: bool = False
    # "Handled" flag for important mail. When the user clicks 「已处理」 on
    # an important email, we keep `important=True` (the lesson lives on as
    # an experience) but flip this to True so the sidebar count drops and
    # the row badge shows the faded variant. Always False for non-important.
    handled: bool = False
    deleted: bool = False
    deleted_at: Optional[str] = None
    imap_uid: Optional[str] = None
    imap_mailbox: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: List[str] = Field(default_factory=list)
    # Thread/source key used by the frontend "同源邮件合并" view.
    # Prefer the earliest References msg-id, then In-Reply-To, then self Message-Id.
    source_message_id: Optional[str] = None
    spam_reason: Optional[str] = None
    # Folders this email has already been auto-forwarded for. Written by the
    # forward-rule hook so that moving an email out and back into the same
    # folder (or re-classifying) does not cause a duplicate forward.
    auto_forwarded_folders: List[str] = Field(default_factory=list)


class EmailUpdate(BaseModel):
    read: Optional[bool] = None
    replied: Optional[bool] = None
    pinned: Optional[bool] = None
    important: Optional[bool] = None
    handled: Optional[bool] = None
    category: Optional[str] = None
    deleted: Optional[bool] = None


class SyncSettings(BaseModel):
    sync_sent: bool = False
    sync_flags: bool = False
    sync_deletes: bool = False
    sync_folders: bool = False
    # How many days of mail to look back when receiving. Combined with the
    # per-mailbox UID watermark (see receive_emails) to give true incremental
    # fetches: every receive only pulls mail received within the last
    # `fetch_days` days that we haven't already seen.
    fetch_days: int = Field(default=30, ge=1, le=100)
    # Auto-receive: when the client-side toggle is on, the frontend fires
    # /api/tasks/receive/start every `auto_receive_interval_minutes`
    # minutes. Stored on the account so the interval survives restarts.
    # 0 = the toggle exists but no interval is chosen; UI clamps the
    # entry to sensible bounds (5–1440 min = 5 min to 24 h).
    auto_receive_interval_minutes: int = Field(default=15, ge=1, le=1440)
    # Server-side auto-receive switch. When on, the backend scheduler runs
    # a receive for this account every `auto_receive_interval_minutes`,
    # whether or not any browser / phone has the UI open.
    auto_receive_enabled: bool = False


class ConfigPayload(BaseModel):
    settings: EmailSettings
    sync: Optional[SyncSettings] = None


class Account(BaseModel):
    id: str
    label: str = ""
    settings: EmailSettings
    sync: SyncSettings = Field(default_factory=SyncSettings)
    owner_user_id: Optional[str] = None


class AccountCreate(BaseModel):
    label: str = ""
    settings: EmailSettings
    sync: Optional[SyncSettings] = None


class AccountUpdate(BaseModel):
    label: Optional[str] = None
    settings: Optional[EmailSettings] = None
    sync: Optional[SyncSettings] = None


class SendResult(BaseModel):
    status: Literal["ok"]
    detail: str


class ReceiveResult(BaseModel):
    status: Literal["ok"]
    fetched: int
    stored: int


class DraftPayload(BaseModel):
    id: Optional[str] = None
    to: str = ""
    cc: str = ""
    bcc: str = ""
    subject: str = ""
    body: str = ""
    attach_from_inbox_id: Optional[str] = None


class DraftRecord(BaseModel):
    id: str
    account_id: str = ""
    to: str = ""
    cc: str = ""
    bcc: str = ""
    subject: str = ""
    body: str = ""
    updated_at: str
    attachments: List[Attachment] = Field(default_factory=list)


class SentRecord(BaseModel):
    id: str
    account_id: str = ""
    from_email: str
    to_email: str
    cc_email: str = ""
    bcc_email: str = ""
    subject: str = ""
    body: str = ""
    sent_at: str
    attachments: List[Attachment] = Field(default_factory=list)
    # Soft-delete: mirrors EmailRecord. When True the record sits in the
    # 回收站 instead of 已发送, and the user can either restore it or hard-
    # purge it. Older records (pre-this-feature) default to False.
    deleted: bool = False
    deleted_at: Optional[str] = None
    # Threading: when this sent record is a reply, we remember which inbox
    # email it answered (reply_to_inbox_id) and the source message-id of
    # that thread (source_message_id). Lets the inbox merge-view fold the
    # outgoing reply into the same row as the original. None for fresh
    # composes (not a reply).
    reply_to_inbox_id: Optional[str] = None
    source_message_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    # "grouped" (default): one wire message with the full recipient list;
    # "independent": N wire messages, each showing only that recipient
    # in To. The record itself still lists everyone in to/cc/bcc so the
    # user can see who they sent to.
    send_mode: str = "grouped"


class SentUpdate(BaseModel):
    """Minimal mutation payload for sent records. Today the only field a
    sent record exposes is the soft-delete flag — sent message bodies /
    headers are immutable. Modelled as Optional[bool] so the route can
    distinguish "explicit false" from "field omitted"."""

    deleted: Optional[bool] = None


# -------- users / auth --------

UserRole = Literal["admin", "normal"]


class User(BaseModel):
    id: str
    username: str
    role: UserRole
    active_account_id: Optional[str] = None
    created_at: str


class UserLogin(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=200)


class UserRegister(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=6, max_length=200)


class AdminUserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=6, max_length=200)
    role: UserRole = "normal"


class PasswordReset(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=200)


class AuthStatus(BaseModel):
    initialized: bool
    current_user: Optional[User] = None
    # Whether POST /api/auth/register will accept new users. Mirrors the
    # XEMAIL_ALLOW_PUBLIC_REGISTER env var on the server; the login page
    # hides its "register" tab when this is False.
    allow_public_register: bool = True
    # Whether /api/auth/password-reset/* is enabled. Mirrors the inverse
    # of XEMAIL_PUBLIC_MODE: in public mode the filesystem-challenge
    # recovery is disabled (an attacker who can read the data dir could
    # otherwise walk in), so the login page hides the "forgot password"
    # link and tells the user to contact the admin instead.
    allow_password_reset: bool = True


# -------- spam classification prompts --------

class UserPrompt(BaseModel):
    id: str
    account_id: str
    user_id: str
    username: str = ""  # decorated server-side for display, not stored
    name: str = ""      # human-friendly identifier, unique within account; used for @ref
    text: str
    target_folder: Optional[str] = None
    created_at: str
    updated_at: Optional[str] = None


class UserPromptCreate(BaseModel):
    name: str = Field(default="", max_length=48)
    text: str = Field(..., min_length=1, max_length=2000)
    target_folder: Optional[str] = None


class UserPromptUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=48)
    text: str = Field(..., min_length=1, max_length=2000)
    target_folder: Optional[str] = None


class SystemPromptUpdate(BaseModel):
    text: str = Field(..., max_length=4000)


class Experience(BaseModel):
    """A user-curated lesson the classifier should keep in mind. Surfaced
    to the LLM as additional general guidance, so it influences future
    classification decisions much like a target-less prompt. Most are
    auto-distilled from the「为何重要/为何取消重要」dialog, but the user
    can also edit / delete / write them manually."""

    id: str
    account_id: str
    user_id: str
    username: str = ""  # decorated server-side for display, not stored
    text: str
    source: str = ""  # e.g. "manual", "important-mark", "important-unmark"
    source_email_id: Optional[str] = None
    created_at: str
    updated_at: Optional[str] = None


class ExperienceCreate(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    source: str = Field(default="manual", max_length=32)
    source_email_id: Optional[str] = None


class ExperienceUpdate(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)


class ExperienceOrganizeAction(BaseModel):
    """One entry in an organize plan. `type` picks the interpretation:

    - keep:  ids stay unchanged
    - drop:  ids get deleted
    - merge: from_ids get deleted, a new experience with new_text is added
    """
    type: str  # "keep" | "drop" | "merge"
    ids: List[str] = Field(default_factory=list)         # keep / drop
    from_ids: List[str] = Field(default_factory=list)    # merge
    text: str = ""                                        # keep (informational echo)
    reason: str = ""                                      # drop
    new_text: str = ""                                    # merge


class ExperienceOrganizePlan(BaseModel):
    actions: List[ExperienceOrganizeAction] = Field(default_factory=list)
    error: Optional[str] = None                           # LLM/parse failure surfaced to UI
    note: Optional[str] = None                            # partial success ("N chunks failed") info


class PromptOrganizeAction(BaseModel):
    """Mirrors ExperienceOrganizeAction but with the extra fields that
    prompts carry: `new_name` (short slug) and `target_folder` (which
    folder the merged prompt routes into — must match all from_ids)."""
    type: str  # "keep" | "drop" | "merge"
    ids: List[str] = Field(default_factory=list)          # keep / drop
    from_ids: List[str] = Field(default_factory=list)     # merge
    text: str = ""                                         # keep (echo)
    reason: str = ""                                       # drop
    new_text: str = ""                                     # merge
    new_name: str = ""                                     # merge
    target_folder: str = ""                                # merge — inherited from group


class PromptOrganizePlan(BaseModel):
    actions: List[PromptOrganizeAction] = Field(default_factory=list)
    error: Optional[str] = None
    note: Optional[str] = None


class RecategorizeSuggestRequest(BaseModel):
    """After the frontend moves an email to a new category (either via
    right-click or drag-and-drop), it asks the backend to propose a
    classification experience derived from that move. `from_category` is
    the pre-move category so the LLM can reason about the delta."""
    from_category: str = ""
    to_category: str


class RecategorizeSuggestion(BaseModel):
    """LLM output shape: a one-sentence generalisable experience, plus a
    hint of whether it duplicates an existing entry.

    `duplicate_of` is null when the LLM judged the candidate to add
    genuinely new coverage; when non-null it references the existing
    experience id that already captures this case, so the frontend can
    offer 「复用」 as the primary action instead of 「新增」."""
    candidate_text: str = ""
    duplicate_of: Optional[str] = None
    similar_text: Optional[str] = None    # server denorms the dup's text for the UI
    reason: str = ""
    error: Optional[str] = None


class RecategorizeConfirmRequest(BaseModel):
    """Frontend closes the suggestion modal with one of three actions:

    - action=add    → save `text` as a new experience
    - action=reuse  → skip creation; existing `reuse_id` already covers this
    - action=skip   → user explicitly declined to record any experience

    `text` is only read on action=add. `reuse_id` is only read on
    action=reuse and must be an experience owned by the active account."""
    action: str  # "add" | "reuse" | "skip"
    text: str = ""
    reuse_id: Optional[str] = None


class ImportanceSuggestRequest(BaseModel):
    """Mirrors RecategorizeSuggestRequest for the ⭐ mark/unmark flow.
    `direction` tells the backend which kind of experience to generate
    (marking-as-important vs. unmarking) — the flip itself is already
    done by the frontend via /update before this call fires."""
    direction: str  # "mark" | "unmark"


class ComposeDraftRequest(BaseModel):
    """Compose-window「自动生成」payload — same shape as a reply intent
    but no original email is referenced. The signature comes from the
    active account's settings.

    `language` lets the user pin the output language regardless of what
    language their intent text is in. Default is 中文 per the product spec.
    Reused by the forward panel (no original-email context required)."""

    intent: str = Field(..., min_length=1, max_length=2000)
    language: Literal["zh", "en"] = "zh"


class ComposeDraftResult(BaseModel):
    body_text: str


class ReplySummaryResult(BaseModel):
    """Reply-window pre-flight: a short Chinese summary of the original
    email (only produced for English mail; non-English returns an empty
    summary with `is_english=False`)."""

    is_english: bool
    summary: str = ""


class AiSummaryResult(BaseModel):
    """Payload for the 阅读页 AI 侧栏「AI 总结」. Short Chinese summary of
    any email regardless of source language."""

    summary: str


class AiTranslateResult(BaseModel):
    """Payload for the 阅读页 AI 侧栏「AI 翻译」. Full Chinese translation
    of the email plus a short Chinese summary, returned together so the
    frontend can render them in one panel."""

    translation: str
    summary: str


class ReplyGenerationRequest(BaseModel):
    """Compose-window「自动回复」payload: the email being replied to plus
    a short user-supplied intent describing what the reply should say.

    `language` pins the output language; default 中文. Overrides the
    historical auto-detect-from-original behavior so users replying in
    Chinese to an English thread (or vice versa) get what they asked for."""

    intent: str = Field(..., min_length=1, max_length=2000)
    language: Literal["zh", "en"] = "zh"


class ReplyGenerationResult(BaseModel):
    reply_text: str


class ImportanceToggleRequest(BaseModel):
    """The「重要」toggle dialog payload: which email, which direction, and
    why. The server flips the flag, asks the LLM to distill a one-line
    experience from (email + reason), and persists that experience."""

    email_id: str
    mark_important: bool
    reason: str = Field(..., min_length=1, max_length=500)


class ImportanceToggleResult(BaseModel):
    email: Optional["EmailRecord"] = None
    experience: Optional[Experience] = None


class RecategorizeRequest(BaseModel):
    """The「移动到」对话框 payload: which email, the destination category,
    and why the user thinks it belongs there. The server moves the email,
    asks the LLM to distill a one-line experience from (email + reason +
    old/new category), and persists that experience."""

    email_id: str
    new_category: str = Field(..., min_length=1, max_length=200)
    reason: str = Field(..., min_length=1, max_length=500)


class RecategorizeResult(BaseModel):
    email: Optional["EmailRecord"] = None
    experience: Optional[Experience] = None


class LlmConfigStatus(BaseModel):
    """Public read view of the global LLM config. Never echoes the API key."""

    configured: bool
    model: str
    provider: str = "DeepSeek"


class SystemModeStatus(BaseModel):
    """Read view of the global runtime mode (dev / prod). Returned to every
    authenticated user so the main page can hide debug-only controls in prod."""

    mode: str


class SystemModeUpdate(BaseModel):
    """Admin-only write payload for switching dev <-> prod."""

    mode: str = Field(..., pattern=r"^(dev|prod)$")


class DesktopSettingsStatus(BaseModel):
    """Admin-only runtime view for desktop launcher preferences."""

    enable_tray: bool
    autostart_supported: bool
    autostart_enabled: bool


class DesktopSettingsUpdate(BaseModel):
    """Admin-only write payload for desktop runtime preferences."""

    enable_tray: Optional[bool] = None
    autostart_enabled: Optional[bool] = None


class LlmConfigUpdate(BaseModel):
    """Settings-page payload for setting the DeepSeek API key. Empty / blank
    is rejected at the route layer."""

    api_key: str = Field(..., min_length=1, max_length=512)


class LlmFieldConfig(BaseModel):
    """Per-account toggle of which raw email fields to include in the
    user-message payload sent to the classifier LLM.

    To and Cc default to True: rules like「只是抄送给我的邮件不要标为
    重要」only work if the LLM can see who's in the To vs Cc lists.
    Turning them off is possible for privacy-conscious deployments but
    breaks any prompt/experience/rule that reasons about recipient roles."""

    include_from: bool = True
    include_to: bool = True
    include_cc: bool = True
    include_subject: bool = True
    include_body: bool = True
    include_attachments: bool = False
    body_char_cap: int = Field(default=2000, ge=0, le=10000)


class FixedRule(BaseModel):
    """A deterministic, non-LLM classification rule. The receive pipeline
    evaluates fixed rules BEFORE invoking DeepSeek; first match wins.

    `name` is a short identifier (unique within the account) that other
    rules / prompts can reference with @name. `nl_text` is what the user
    typed (may itself contain @refs); `program` is the AST DeepSeek
    produced after server-side expansion of those refs. Runtime
    classification only reads `program`.
    """

    id: str
    account_id: str
    user_id: str
    username: str = ""  # decorated server-side for display, not stored
    name: str = ""      # account-unique identifier; targetable by @name
    nl_text: str
    explanation: str = ""
    program: Dict = Field(default_factory=dict)
    code_preview: str = ""
    refs: List[str] = Field(default_factory=list)  # denormalized @name dependencies
    # A rule can affect two things independently:
    #   1. `target_folder` — where to route the email. Empty means "do NOT
    #      short-circuit the classifier; keep whatever category the LLM
    #      picks for this email". A rule with no folder + no importance
    #      action is a no-op and is rejected on save.
    #   2. `mark_important` / `unmark_important` — override the LLM's
    #      importance verdict. Mutually exclusive; both false = don't touch.
    #      An importance-only rule (no target_folder) still runs the LLM for
    #      the category, then post-hoc overrides the importance flag.
    target_folder: str = ""
    mark_important: bool = False
    unmark_important: bool = False
    created_at: str
    updated_at: Optional[str] = None


class FixedRuleCompileRequest(BaseModel):
    """Settings panel: 'please translate this NL into a program for me to
    review before I save it.' No persistence at this stage. `name` and
    `editing_id` are passed so the server can do cycle detection against the
    rule that's about to be created/updated."""

    nl_text: str = Field(..., min_length=1, max_length=2000)
    # Empty = importance-only rule (doesn't override the LLM's category).
    target_folder: str = Field(default="", max_length=128)
    name: str = Field(default="", max_length=48)
    editing_id: Optional[str] = None
    mark_important: bool = False
    unmark_important: bool = False


class FixedRuleCompileResponse(BaseModel):
    nl_text: str
    target_folder: str = ""
    explanation: str
    code_preview: str
    program: Dict
    name: str = ""
    expanded_nl: str = ""
    refs: List[str] = Field(default_factory=list)
    mark_important: bool = False
    unmark_important: bool = False


class FixedRuleValidateRequest(BaseModel):
    """Settings panel: 'I edited the AST by hand — is it still well-formed?'
    Returns errors and a refreshed pseudo-code preview, but does not persist."""

    program: Dict


class FixedRuleValidateResponse(BaseModel):
    valid: bool
    errors: List[str] = Field(default_factory=list)
    code_preview: str = ""


class FixedRuleCreate(BaseModel):
    """Save the user-confirmed translation. The client should send back
    exactly what /compile returned (plus the chosen folder) so the
    explanation and pseudo-code shown to the user are the ones we persist."""

    name: str = Field(default="", max_length=48)
    nl_text: str = Field(..., min_length=1, max_length=2000)
    explanation: str = Field(default="", max_length=500)
    code_preview: str = Field(default="", max_length=4000)
    program: Dict
    refs: List[str] = Field(default_factory=list)
    # Empty target_folder = importance-only rule (see FixedRule docstring).
    target_folder: str = Field(default="", max_length=128)
    mark_important: bool = False
    unmark_important: bool = False


class FixedRuleUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=48)
    nl_text: Optional[str] = Field(default=None, min_length=1, max_length=2000)
    explanation: Optional[str] = Field(default=None, max_length=500)
    code_preview: Optional[str] = Field(default=None, max_length=4000)
    program: Optional[Dict] = None
    refs: Optional[List[str]] = None
    # Explicitly allow empty string to switch a rule to importance-only.
    target_folder: Optional[str] = Field(default=None, max_length=128)
    mark_important: Optional[bool] = None
    unmark_important: Optional[bool] = None


class FixedRuleReorder(BaseModel):
    """Replace the rule list for the active account with this exact ordering;
    earlier IDs win when multiple rules could match an email."""

    rule_ids: List[str] = Field(..., min_length=0)


class PromptsView(BaseModel):
    system: str
    system_is_default: bool
    items: List[UserPrompt] = Field(default_factory=list)
    fixed_rules: List[FixedRule] = Field(default_factory=list)
    experiences: List[Experience] = Field(default_factory=list)
    field_config: LlmFieldConfig = Field(default_factory=LlmFieldConfig)
    available_folders: List[str] = Field(default_factory=list)


class ClassifyUnsortedResult(BaseModel):
    classified: int
    remaining: int
    total: int


# -------- folder → email auto-forward --------
#
# One row per (folder, destination). When an email's `category` first lands
# on `folder` (via LLM classify, right-click move, or scope-reclassify), the
# email is auto-forwarded to `destination` via the account's own SMTP. The
# email record remembers which folders it has already been forwarded for,
# so toggling the rule off/on or re-classifying never doubles the send.

class ForwardRule(BaseModel):
    folder: str = Field(..., min_length=1, max_length=256)
    destination: EmailStr
    enabled: bool = True


class ForwardRulesPayload(BaseModel):
    rules: List[ForwardRule] = Field(default_factory=list)


# -------- contacts (per-account address book) --------

class Contact(BaseModel):
    id: str
    account_id: str = ""
    name: str = ""
    email: EmailStr
    tags: List[str] = Field(default_factory=list)
    note: str = ""
    created_at: str
    updated_at: Optional[str] = None


class ContactCreate(BaseModel):
    name: str = Field(default="", max_length=120)
    email: EmailStr
    tags: List[str] = Field(default_factory=list)
    note: str = Field(default="", max_length=2000)


class ContactUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    email: Optional[EmailStr] = None
    tags: Optional[List[str]] = None
    note: Optional[str] = Field(default=None, max_length=2000)


# -------- background tasks (receive / classify / reclassify) --------

class TaskInfo(BaseModel):
    """Snapshot of a long-running task; polled by the UI to drive the
    progress modal + pause/cancel buttons."""

    id: str
    kind: str  # "receive" | "classify_unsorted" | "reclassify_all"
    label: str
    status: str  # "running" | "paused" | "done" | "error" | "cancelled"
    progress: Dict[str, Any] = Field(default_factory=dict)
    result: Dict[str, Any] = Field(default_factory=dict)
    error: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0
    finished_at: Optional[float] = None


class ActiveTaskResponse(BaseModel):
    task: Optional[TaskInfo] = None


class ReceiveTaskStartRequest(BaseModel):
    days: Optional[int] = Field(default=None, ge=1, le=100)
