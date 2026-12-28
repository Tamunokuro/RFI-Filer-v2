"""
email_ingestion.pipeline.pipeline
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
EmailIngestionPipeline — the single entry point that wires every layer together.

Flow per email config
---------------------
1. get_provider(config)            → BaseEmailProvider
2. provider.fetch_unseen()         → list[RawEmail]
3. MimeEmailParser.parse(raw)      → ParsedEmail
4. CompositeProjectMatcher.match() → MatchResult
5. Dedup check (message_id)
6. RfiCreator.save_inbound()       → InboundEmail
7a. confidence ≥ threshold  → RfiCreator.auto_create_rfi()
7b. confidence <  threshold → leave as PENDING for manual review

The pipeline is intentionally free of ORM imports beyond the EmailConfig
query — all DB writes are delegated to RfiCreator.
"""

from __future__ import annotations

import logging
import re as _re
from datetime import timezone

from django.utils import timezone as dj_timezone

from email_ingestion.matching.composite import CompositeProjectMatcher
from email_ingestion.models import EmailConfig, EmailFolder, InboundEmail
from email_ingestion.parsing.dataclasses import ParsedEmail
from email_ingestion.parsing.mime import MimeEmailParser
from email_ingestion.pipeline.rfi_creator import RfiCreator
from email_ingestion.providers.base import ProviderError
from email_ingestion.providers.factory import get_provider

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Email type detection
# ---------------------------------------------------------------------------

_RFI_KEYWORDS: list[str] = [
    "rfi", "request for information", "request for info",
    "clarification request", "rfi-", "rfi –", "rfi –",
]

_PCN_KEYWORDS: list[str] = [
    "pcn", "project change notice", "change notice", "change order",
    "co-", "pcn-", "si-", "site instruction", "change directive", "cd-",
    "construction change directive", "supplemental instruction",
]

# Sender domains that indicate app / system notification emails
_APP_SENDER_DOMAINS: list[str] = [
    "asana.com", "jira.atlassian.net", "atlassian.net", "github.com",
    "gitlab.com", "monday.com", "basecamp.com", "trello.com",
    "slack.com", "teams.microsoft.com", "notifications.microsoft.com",
    "zapier.com", "hubspot.com", "salesforce.com", "notion.so",
    "linear.app", "clickup.com",
]


# Local-part markers identifying an automated / no-reply notification sender.
# Used to tell a construction-tool's RFI notification apart from a human's RFI
# email, so platform notifications are filed rather than turned into new RFIs.
_AUTOMATED_SENDER_MARKERS: list[str] = [
    "no-reply", "noreply", "no_reply", "donotreply", "do-not-reply",
    "notification", "notifications", "notify", "automated", "auto-reply",
    "mailer", "mailer-daemon", "system", "alerts", "alert", "updates",
]

# Matches an RFI reference in text: "RFI #123", "RFI-045", "RFI 123",
# "RFI No. 7", "RFI123". Captures the number plus an optional trailing letter.
_RFI_REF_RE = _re.compile(
    r"\bRFI[\s:#\-]*(?:no\.?|number|num\.?)?[\s:#\-]*(\d{1,6}[A-Za-z]?)",
    _re.IGNORECASE,
)


def _is_automated_sender(sender_email: str) -> bool:
    """True when the sender's local-part looks like an automated/no-reply address."""
    local = (sender_email or "").split("@", 1)[0].lower()
    return any(marker in local for marker in _AUTOMATED_SENDER_MARKERS)


def _extract_external_rfi_ref(parsed: ParsedEmail) -> str:
    """Return a normalised external RFI reference (e.g. "RFI-123") found in the
    subject or the start of the body, or "" when none is present."""
    text = f"{parsed.subject or ''}\n{(parsed.body_text or '')[:300]}"
    m = _RFI_REF_RE.search(text)
    return f"RFI-{m.group(1).upper()}" if m else ""


def _detect_email_type(parsed: ParsedEmail) -> str:
    """
    Classify an email as rfi / pcn / app_email / rfi_notification / other.

    Checks are ordered from most-specific to least-specific:
    1. App notification (sender domain match)
    2. RFI notification (automated sender referencing an RFI)
    3. PCN / contract change (keyword match)
    4. RFI (keyword match)
    5. Other
    """
    subject_lower = (parsed.subject or "").lower()
    body_lower    = (parsed.body_text or "")[:500].lower()
    sender_lower  = (parsed.sender_email or "").lower()
    combined      = f"{subject_lower} {body_lower}"

    # App notifications — check sender domain first (most reliable signal)
    if any(domain in sender_lower for domain in _APP_SENDER_DOMAINS):
        return InboundEmail.EmailType.APP_EMAIL

    # Platform RFI notification — an automated sender (no-reply@, notifications@,
    # etc.) whose subject/body references an RFI. These come from tools like
    # Autodesk Build or Procore where the platform is the system of record, so
    # they are filed as notifications and never auto-converted into a new RFI.
    if _is_automated_sender(parsed.sender_email) and _extract_external_rfi_ref(parsed):
        return InboundEmail.EmailType.RFI_NOTIFICATION

    # PCN / contract change
    if any(kw in combined for kw in _PCN_KEYWORDS):
        return InboundEmail.EmailType.PCN

    # RFI
    if any(kw in combined for kw in _RFI_KEYWORDS):
        return InboundEmail.EmailType.RFI

    return InboundEmail.EmailType.OTHER


def _alnum(text: str) -> str:
    """Strip everything except letters/digits — used for fuzzy keyword matching."""
    return _re.sub(r"[^a-z0-9]", "", text.lower())


def _match_folder(parsed: ParsedEmail) -> "EmailFolder | None":
    """
    Find the first EmailFolder whose keywords appear in the email.

    Matching strategy (tried in order until one hits):
      1. Exact substring — keyword appears verbatim in sender + subject + body.
      2. Normalised substring — all non-alphanumeric chars stripped from both
         keyword and text before comparing.  This makes "GCKey Sign-In" match
         "GC Key Sign-In", "GCKEY SIGN IN", "GCKey-SignIn", etc.
         Only applied when the stripped keyword is ≥ 5 chars (avoids false
         positives from very short tokens like "in", "at", "no").

    Text checked: sender_email + subject + first 400 chars of body.
    """
    folders = list(EmailFolder.objects.all())
    if not folders:
        return None

    sender_lower  = (parsed.sender_email or "").lower()
    subject_lower = (parsed.subject or "").lower()
    body_lower    = (parsed.body_text or "")[:400].lower()
    check_text    = f"{sender_lower} {subject_lower} {body_lower}"
    check_alnum   = _alnum(check_text)

    for folder in folders:
        for kw in (folder.keywords or []):
            if not kw:
                continue
            kw_lower = kw.lower()
            # 1. Exact substring
            if kw_lower in check_text:
                return folder
            # 2. Normalised (strips spaces, hyphens, punctuation)
            kw_alnum = _alnum(kw)
            if len(kw_alnum) >= 5 and kw_alnum in check_alnum:
                return folder

    return None


class EmailIngestionPipeline:
    """
    Processes all active EmailConfigs in one run.

    Designed to be instantiated fresh per management-command invocation so
    there is no stale state between cron runs.

    Dependencies are injected so the pipeline is testable without real
    IMAP connections or a live database.
    """

    def __init__(
        self,
        parser: MimeEmailParser | None = None,
        matcher: CompositeProjectMatcher | None = None,
        creator: RfiCreator | None = None,
    ) -> None:
        self._parser = parser or MimeEmailParser()
        self._matcher = matcher or CompositeProjectMatcher()
        self._creator = creator or RfiCreator()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_all(self) -> dict[str, int]:
        """
        Process every active EmailConfig.
        Returns a summary dict: {config_label: emails_processed}.
        """
        configs = EmailConfig.objects.filter(is_active=True)
        if not configs.exists():
            logger.info("No active email configs found — nothing to do.")
            return {}

        summary: dict[str, int] = {}
        for config in configs:
            count = self._process_config(config)
            summary[config.label] = count

        return summary

    def run_one(self, config: EmailConfig) -> int:
        """
        Process a single EmailConfig. Returns number of emails processed.

        Unlike run_all (cron), provider errors are re-raised so an on-demand
        poll can tell the user their connection failed instead of silently
        reporting "0 new emails".
        """
        return self._process_config(config, reraise_provider_errors=True)

    # ------------------------------------------------------------------
    # Internal orchestration
    # ------------------------------------------------------------------

    def _process_config(
        self, config: EmailConfig, reraise_provider_errors: bool = False
    ) -> int:
        logger.info("Processing config: %s (%s)", config.label, config.username)
        processed = 0
        provider_error: ProviderError | None = None

        try:
            provider = get_provider(config)
            raw_emails = provider.fetch_unseen()
        except ProviderError as exc:
            logger.error("Provider error for '%s': %s", config.label, exc)
            provider_error = exc
            raw_emails = []   # fall through so last_polled_at is always stamped

        for raw in raw_emails:
            try:
                if self._process_single(raw, config):
                    processed += 1
            except Exception:
                logger.exception(
                    "Unhandled error processing UID %s from '%s'",
                    raw.uid,
                    config.label,
                )

        # Always stamp — even when the connection failed — so the UI shows
        # "Last polled: <time>" rather than "Never" after every attempt.
        config.last_polled_at = dj_timezone.now()
        config.save(update_fields=["last_polled_at"])

        if provider_error is not None and reraise_provider_errors:
            raise provider_error

        logger.info(
            "Config '%s' done — %d email(s) processed.", config.label, processed
        )
        return processed

    def _process_single(self, raw, config: EmailConfig) -> bool:
        """Parse, classify, match, dedup, and persist one raw email.

        Returns True if a new InboundEmail was saved, False for duplicates.
        """

        parsed = self._parser.parse(raw)

        # --- Deduplication ---
        if InboundEmail.objects.filter(message_id=parsed.message_id).exists():
            logger.debug("Skipping duplicate message_id: %s", parsed.message_id)
            return False

        # --- Classify email type ---
        email_type = _detect_email_type(parsed)

        # --- Project matching (still run for all types — useful for PCNs too) ---
        match = self._matcher.match(parsed)

        logger.info(
            "Email '%s' from %s → type=%s project=%s conf=%.2f",
            parsed.subject[:60],
            parsed.sender_email,
            email_type,
            match.project,
            match.confidence,
        )

        # --- Decide status ---
        # App notifications and platform RFI notifications are informational —
        # they are filed immediately rather than queued for RFI review.
        if email_type in (
            InboundEmail.EmailType.APP_EMAIL,
            InboundEmail.EmailType.RFI_NOTIFICATION,
        ):
            initial_status = InboundEmail.Status.FILED
        else:
            initial_status = InboundEmail.Status.PENDING

        inbound = self._creator.save_inbound(parsed, match, config, status=initial_status)

        # --- Set email type ---
        inbound.email_type = email_type
        update_fields = ["email_type"]

        # --- Record any external RFI reference parsed from the subject/body ---
        external_ref = _extract_external_rfi_ref(parsed)
        if external_ref:
            inbound.external_ref = external_ref
            update_fields.append("external_ref")

        # --- Assign folder for ANY matching email (not just app emails) ---
        # Folder keywords act as an organisational tag regardless of type.
        # APP_EMAIL status was already set to FILED above; other types stay PENDING.
        folder = _match_folder(parsed)
        if folder:
            inbound.folder = folder
            update_fields.append("folder")
            logger.info(
                "Assigned InboundEmail #%d to folder '%s'", inbound.pk, folder.name
            )

        inbound.save(update_fields=update_fields)

        # --- Auto-create RFI if it's an RFI type and confidence meets threshold ---
        if (
            email_type in (InboundEmail.EmailType.RFI, InboundEmail.EmailType.OTHER)
            and match.confidence >= config.auto_create_threshold
            and match.project
        ):
            self._creator.auto_create_rfi(inbound)
        elif email_type == InboundEmail.EmailType.PCN:
            # PCN emails stay PENDING for manual review — they need to be
            # linked to a specific RFI response before a ContractChange is raised.
            logger.info(
                "InboundEmail #%d detected as PCN — left in PENDING for manual review.",
                inbound.pk,
            )

        return True
