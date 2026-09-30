from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from os import getenv
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import parse_qsl, unquote_to_bytes, urlencode, urljoin, urlparse

from app.browser.browser_session import (
    BrowserContextShutdownResult,
    browser_error_kind,
    open_persistent_1688_context_for_profile,
)
from app.browser.chrome_process_session import INTERACTIVE_1688_LANDING_URL
from app.browser.profile_identity import resolve_browser_profile_identity
from app.db.models import User1688AuthSessionStatus
from app.db.repositories import get_latest_user_1688_auth_session, resolve_user_1688_profile_dir
from app.services.browser_profile_lock import acquire_1688_browser_profile_lock
from app.services.interactive_connect_access import (
    PROTECTED_1688_NOVNC_DISPLAY,
    interactive_connect_access_registry,
)
from app.services.production_1688_auth_service import apply_production_auth_verification
from app.services.uc_connect_service import (
    InteractiveChromeConnectOwner,
    InteractiveConnectObservation,
    InteractiveConnectOutcome,
    configured_interactive_1688_display,
)
import app.services.user_1688_session_service as user_1688_session_service
from app.services.user_1688_session_service import (
    User1688AuthSessionView,
    mark_auth_session_connected,
    mark_auth_session_expired,
    mark_auth_session_failed,
    mark_auth_session_waiting_for_login,
)

logger = logging.getLogger(__name__)
_auth_event_logger = logging.getLogger("uvicorn.error.auth_1688")
_auth_event_logger.setLevel(logging.INFO)

AuthBrowserPublicStatus = Literal[
    "waiting",
    "browser_starting",
    "waiting_for_scan",
    "waiting_for_phone_confirm",
    "phone_binding_required",
    "security_verification_required",
    "verification_in_progress",
    "verification_still_required",
    "email_verification_required",
    "connected",
    "login_required",
    "workspace_verification_pending",
    "stale_runtime",
    "failed",
]

_POST_CONFIRM_CHECK_ATTEMPTS = 3
_POST_CONFIRM_CHECK_DELAY_SECONDS = 1.0
_CHALLENGE_REINSPECTION_DELAYS_SECONDS = (0.25, 0.75)
_WORKSPACE_STABILIZATION_DELAYS_SECONDS = (2.0, 2.0, 2.0, 2.0, 2.0, 2.0)
_COLD_WORKSPACE_STABILIZATION_DELAYS_SECONDS = (2.0, 2.0, 2.0, 2.0, 2.0, 2.0)
_INITIAL_LOGIN_NAVIGATION_TIMEOUT_MS = 45_000
_INITIAL_LOGIN_NAVIGATION_RETRY_BACKOFF_SECONDS = 2.5
_FRESH_QR_REQUEST_COOLDOWN_SECONDS = 15.0
_AUTH_CHAT_CAPABILITY_PROBE_NAVIGATION_TIMEOUT_MS = 12_000
_AUTH_CHAT_CAPABILITY_PROBE_OBSERVATION_ATTEMPTS = 6
_AUTH_CHAT_CAPABILITY_PROBE_OBSERVATION_DELAY_SECONDS = 0.5
_AUTH_CHAT_CAPABILITY_WEBIM_URL = (
    "https://air.1688.com/app/ocms-fusion-components-1688/"
    "def_cbu_web_im/index.html"
)
_AUTH_CHAT_CAPABILITY_WEBIM_OUTER_PATH = (
    "/app/ocms-fusion-components-1688/def_cbu_web_im/index.html"
)
_AUTH_CHAT_CAPABILITY_WEBIM_CORE_PATH = (
    "/app/ocms-fusion-components-1688/def_cbu_web_im_core/index.html"
)
_AUTH_CHAT_CAPABILITY_WEBIM_DOM_MARKERS = ("消息",)
_EMAIL_CODE_REQUEST_COOLDOWN_SECONDS = 60
_EMAIL_CODE_REQUEST_CONFIRM_DELAYS_SECONDS = (0.0, 0.25, 0.75)
_EMAIL_OTP_SUBMIT_CONFIRM_DELAYS_SECONDS = (0.0, 0.25, 0.75, 1.5)
_EMAIL_OTP_POST_SUBMIT_DELAYS_SECONDS = (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 4.0)

_LOGIN_UI_MARKERS = (
    "\u5bc6\u7801\u767b\u5f55",
    "\u77ed\u4fe1\u767b\u5f55",
    "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7",
    "\u626b\u7801\u767b\u5f55",
    "\u4f7f\u75281688/\u6dd8\u5b9dapp\u626b\u7801\u767b\u5f55",
)
_LOGIN_REQUIRED_UI_MARKERS = (
    "\u767b\u5f55\u67e5\u770b\u66f4\u591a\u4f18\u60e0",
    "\u767b\u5f55\u540e\u67e5\u770b",
    "\u8bf7\u5148\u767b\u5f55",
    "\u7acb\u5373\u767b\u5f55",
)
_CONNECTED_COOKIE_NAMES = {
    "_nk_",
    "cookie2",
    "sgcookie",
    "tracknick",
    "unb",
}
_CONNECTED_TEXT_MARKERS = (
    "\u9000\u51fa\u767b\u5f55",
    "\u6d88\u606f\u4e2d\u5fc3",
    "\u4e70\u5bb6\u4e2d\u5fc3",
)
_BUYER_WORKSPACE_TITLE_MARKER = "\u4e70\u5bb6\u5de5\u4f5c\u53f0"
_BUYER_WORKSPACE_ADDITIONAL_MARKERS = (
    ("authenticated_account_control", "\u9000\u51fa\u767b\u5f55"),
    ("authenticated_top_navigation", "\u6211\u76841688"),
    ("buyer_order_dashboard", "\u6211\u7684\u8ba2\u5355"),
    ("buyer_order_dashboard", "\u8ba2\u5355\u7ba1\u7406"),
    ("buyer_order_dashboard", "\u5df2\u4e70\u5230\u7684\u8d27\u54c1"),
    ("buyer_navigation", "\u4e70\u5bb6\u4e2d\u5fc3"),
    ("buyer_navigation", "\u6d88\u606f\u4e2d\u5fc3"),
)
_CHAT_TEXT_MARKERS = (
    "\u65fa\u65fa",
    "\u8054\u7cfb\u4eba",
    "\u53d1\u9001",
)
_QR_EXPIRED_MARKERS = (
    "\u4e8c\u7ef4\u7801\u5df2\u5931\u6548",
    "\u5237\u65b0\u4e8c\u7ef4\u7801",
)
_QR_SCANNED_SUCCESS_MARKERS = (
    "\u626b\u63cf\u6210\u529f",
    "\u626b\u7801\u6210\u529f",
    "\u5df2\u626b\u7801",
)
_PHONE_CONFIRMATION_MARKERS = (
    "\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55",
    "\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4",
    "\u8bf7\u5728\u624b\u673a\u7aef\u786e\u8ba4\u767b\u5f55",
    "\u8bf7\u5728\u624b\u673a\u7aef\u786e\u8ba4",
    "\u8bf7\u786e\u8ba4\u767b\u5f55",
    "\u767b\u5f55\u786e\u8ba4",
    "\u624b\u673a\u786e\u8ba4",
)
_POST_OTP_SMS_CHALLENGE_MARKERS = (
    "\u77ed\u4fe1\u9a8c\u8bc1\u7801",
    "\u624b\u673a\u9a8c\u8bc1\u7801",
    "\u83b7\u53d6\u77ed\u4fe1\u9a8c\u8bc1\u7801",
)
_POST_OTP_QR_CHALLENGE_MARKERS = (
    "\u626b\u7801\u767b\u5f55",
    "\u4f7f\u75281688/\u6dd8\u5b9dapp\u626b\u7801\u767b\u5f55",
    *_QR_EXPIRED_MARKERS,
    *_QR_SCANNED_SUCCESS_MARKERS,
)
_AUTH_SUCCESS_TEXT_MARKERS = (
    "\u767b\u5f55\u6210\u529f",
    "\u6b22\u8fce\u60a8",
)
_SECURITY_CHALLENGE_TEXT_MARKERS = (
    ("login_verification_operation", "\u5373\u5c06\u8fdb\u884c\u767b\u5f55\u9a8c\u8bc1\u64cd\u4f5c"),
    ("security_product_check", "\u6b63\u5728\u68c0\u6d4b\u4f60\u7684\u5b89\u5168\u4ea7\u54c1"),
    ("identity_confirmation", "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1"),
)
_EMAIL_CHALLENGE_TEXT_MARKERS = (
    ("email_verification", "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1"),
    ("request_code", "\u70b9\u51fb\u514d\u8d39\u83b7\u53d6"),
    ("six_digit_code", "6\u4f4d\u6570\u5b57"),
    ("confirm_code", "\u786e\u5b9a"),
)
_SECURITY_CHALLENGE_TITLE_MARKERS = (
    ("title_security_verification", "\u767b\u5f55\u9a8c\u8bc1"),
    ("title_security_check", "\u5b89\u5168\u9a8c\u8bc1"),
)
_EMAIL_CHALLENGE_TITLE_MARKERS = (
    ("title_email_verification", "\u90ae\u7bb1\u9a8c\u8bc1"),
)
_SECURITY_CHALLENGE_URL_MARKERS = (
    "security",
    "verification",
    "challenge",
    "risk",
    "safe",
    "login_check",
    "account_check",
)
_SECURITY_CHALLENGE_DOM_SELECTORS = (
    ("security_form", 'form[action*="verify" i], form[action*="security" i]'),
    ("security_frame", 'iframe[src*="verify" i], iframe[src*="security" i]'),
)
_EMAIL_CHALLENGE_DOM_SELECTORS = (
    ("email_field", 'input[type="email"], input[name*="email" i]'),
    ("otp_field", 'input[autocomplete="one-time-code"], input[maxlength="6"], input[name*="code" i], input[id*="code" i]'),
    ("request_code_control", 'button:has-text("\u70b9\u51fb\u514d\u8d39\u83b7\u53d6"), [role="button"]:has-text("\u70b9\u51fb\u514d\u8d39\u83b7\u53d6")'),
)
_EMAIL_CODE_REQUEST_TEXT_MARKERS = (
    ("request_code_click_free", "\u70b9\u51fb\u514d\u8d39\u83b7\u53d6"),
    ("request_code_get", "\u83b7\u53d6\u9a8c\u8bc1\u7801"),
    ("request_code_free", "\u514d\u8d39\u83b7\u53d6"),
)
_EMAIL_CODE_REQUEST_SELECTOR = ", ".join(
    selector.format(marker=marker)
    for _, marker in _EMAIL_CODE_REQUEST_TEXT_MARKERS
    for selector in (
        'button:has-text("{marker}")',
        '[role="button"]:has-text("{marker}")',
        'a:has-text("{marker}")',
        'input[type="button"][value*="{marker}"]',
        'input[type="submit"][value*="{marker}"]',
        'button[aria-label*="{marker}"]',
        'a[aria-label*="{marker}"]',
        'input[type="button"][aria-label*="{marker}"]',
        'input[type="submit"][aria-label*="{marker}"]',
        '[role="button"][aria-label*="{marker}"]',
    )
)
_EMAIL_OTP_INPUT_SELECTOR = (
    'input[autocomplete="one-time-code"], input[maxlength="6"], '
    'input[name*="code" i], input[id*="code" i], input[name*="otp" i], '
    'input[id*="otp" i], input[type="tel"], input[type="number"], '
    'input[inputmode="numeric"], input[inputmode="decimal"], '
    'input[placeholder*="\u9a8c\u8bc1\u7801"], input[placeholder*="6"]'
)
_EMAIL_OTP_CONFIRM_TEXT_MARKERS = (
    ("confirm_definite", "\u786e\u5b9a"),
    ("confirm_confirm", "\u786e\u8ba4"),
    ("confirm_submit", "\u63d0\u4ea4"),
    ("confirm_verify", "\u9a8c\u8bc1"),
    ("confirm_next", "\u4e0b\u4e00\u6b65"),
    ("confirm_complete", "\u5b8c\u6210"),
)
_EMAIL_CODE_CONFIRM_SELECTOR = (
    'button, input[type="submit" i], input[type="button" i], '
    'a, [role="button" i], [onclick]'
)
_EMAIL_OTP_CONFIRM_STRUCTURE_PROBE = r"""
(control, otpInput) => {
    const normalize = value => String(value || "").normalize("NFKC").replace(/\s+/g, "");
    const labelCategories = new Map([
        ["\u786e\u5b9a", "confirm_definite"],
        ["\u786e\u8ba4", "confirm_confirm"],
        ["\u63d0\u4ea4", "confirm_submit"],
        ["\u9a8c\u8bc1", "confirm_verify"],
        ["\u4e0b\u4e00\u6b65", "confirm_next"],
        ["\u5b8c\u6210", "confirm_complete"],
    ]);
    const challengeContainer = element => element && element.closest([
        '[role="dialog"]', '[aria-modal="true"]',
        '[class*="challenge" i]', '[id*="challenge" i]',
        '[class*="verify" i]', '[id*="verify" i]',
        '[class*="identity" i]', '[id*="identity" i]'
    ].join(','));
    const controlForm = control.form || control.closest('form');
    const otpForm = otpInput && (otpInput.form || otpInput.closest('form'));
    const controlContainer = challengeContainer(control);
    const otpContainer = challengeContainer(otpInput);
    const clickableSelector = 'button, a, input[type="submit" i], input[type="button" i], [role="button" i], [onclick]';
    const descendants = Array.from(control.querySelectorAll('*'));
    const descendantCategory = descendants
        .filter(element => element.closest(clickableSelector) === control)
        .map(element => labelCategories.get(normalize(element.textContent)))
        .find(Boolean) || "none";
    const tag = String(control.tagName || "").toLowerCase();
    const role = String(control.getAttribute('role') || "").toLowerCase();
    const type = String(control.getAttribute('type') || "").toLowerCase();
    const effectiveType = String(control.type || (tag === 'button' ? 'submit' : type)).toLowerCase();
    const submitCapable = (tag === 'button' && effectiveType === 'submit') ||
        (tag === 'input' && effectiveType === 'submit');
    return {
        form_associated: Boolean(controlForm),
        otp_form_associated: Boolean(otpForm),
        same_form: Boolean(controlForm && otpForm && controlForm === otpForm),
        same_challenge_container: Boolean(
            (controlContainer && otpContainer && controlContainer === otpContainer) ||
            (!controlContainer && !otpContainer && control.parentElement === otpInput?.parentElement)
        ),
        submit_capable: submitCapable,
        clickable_ancestor: Boolean(
            tag === 'button' || tag === 'a' || role === 'button' ||
            (tag === 'input' && (type === 'submit' || type === 'button')) ||
            control.hasAttribute('onclick')
        ),
        descendant_label_match: descendantCategory !== "none",
        descendant_label_category: descendantCategory,
    };
}
"""
_PHONE_BINDING_LABEL = "\u7ed1\u5b9a\u624b\u673a"
_PHONE_BINDING_HEADING_SELECTOR = "h1, h2, h3, h4, h5, h6, [role=\"heading\" i]"
_PHONE_BINDING_CONTROL_SELECTOR = (
    'button, input[type="submit" i], input[type="button" i], '
    'a, [role="button" i]'
)
_PHONE_BINDING_SAME_CONTAINER_PROBE = r"""
(control, heading) => {
    const phone_binding_same_container = true;
    const normalized = value => String(value || '').normalize('NFKC').replace(/\s+/g, '');
    const exactLabel = value => normalized(value) === '\u7ed1\u5b9a\u624b\u673a';
    const valuesForControl = element => [
        element && (element.innerText || element.textContent),
        element && element.value,
        element && element.getAttribute('aria-label'),
        element && element.getAttribute('title'),
    ];
    const rootAndDescendants = (root, selector) => {
        if (!root) {
            return [];
        }
        const values = Array.from(root.querySelectorAll(selector));
        if (root.matches && root.matches(selector)) {
            values.unshift(root);
        }
        return values;
    };
    let candidateRoot = heading;
    while (candidateRoot && !candidateRoot.contains(control)) {
        candidateRoot = candidateRoot.parentElement;
    }
    const rootTag = candidateRoot && String(candidateRoot.tagName || '').toLowerCase();
    const rootRole = candidateRoot && String(candidateRoot.getAttribute('role') || '').toLowerCase();
    const rootIsDocument = (
        candidateRoot === document.body ||
        candidateRoot === document.documentElement ||
        rootTag === 'body' ||
        rootTag === 'html'
    );
    const rootCategory = !candidateRoot
        ? 'none'
        : rootIsDocument
        ? 'document_root'
        : rootTag === 'form'
        ? 'form'
        : rootTag === 'section'
        ? 'section'
        : rootRole === 'dialog' || candidateRoot.getAttribute('aria-modal') === 'true'
        ? 'dialog'
        : 'generic_container';
    let rootDepth = 0;
    let depthNode = candidateRoot;
    while (depthNode && depthNode.parentElement) {
        rootDepth += 1;
        depthNode = depthNode.parentElement;
    }
    const exactHeadings = rootAndDescendants(
        candidateRoot,
        'h1, h2, h3, h4, h5, h6, [role="heading" i]'
    ).filter(element => exactLabel(element.innerText || element.textContent));
    const exactControls = rootAndDescendants(
        candidateRoot,
        'button, input[type="submit" i], input[type="button" i], a, [role="button" i]'
    ).filter(element => valuesForControl(element).some(exactLabel));
    const headingForm = heading && heading.closest('form');
    const controlForm = control && control.closest('form');
    const sameForm = Boolean(headingForm && controlForm && headingForm === controlForm);
    const formConflict = Boolean(
        (headingForm || controlForm) &&
        (!headingForm || !controlForm || headingForm !== controlForm)
    );
    const nodeSetsOverlap = Boolean(
        candidateRoot &&
        candidateRoot.contains(heading) &&
        candidateRoot.contains(control)
    );
    return {
        same_container: Boolean(
            phone_binding_same_container &&
            !rootIsDocument &&
            nodeSetsOverlap &&
            exactHeadings.length === 1 &&
            exactControls.length === 1 &&
            !formConflict
        ),
        candidate_root_tag: rootTag || 'none',
        candidate_root_dom_depth: rootDepth,
        nearest_common_ancestor_category: rootCategory,
        same_form: sameForm,
        form_conflict: formConflict,
        node_sets_overlap: nodeSetsOverlap,
        canonical_heading_count: exactHeadings.length,
        canonical_control_count: exactControls.length,
        heading_tag: heading && String(heading.tagName || '').toLowerCase() || 'none',
        heading_role: heading && String(heading.getAttribute('role') || '').toLowerCase() || 'none',
        heading_type: heading && String(heading.getAttribute('type') || '').toLowerCase() || 'none',
        control_tag: control && String(control.tagName || '').toLowerCase() || 'none',
        control_role: control && String(control.getAttribute('role') || '').toLowerCase() || 'none',
        control_type: control && String(control.getAttribute('type') || '').toLowerCase() || 'none',
    };
}
"""
_EMAIL_OTP_REJECTED_TEXT_MARKERS = (
    ("incorrect_code", "\u9a8c\u8bc1\u7801\u9519\u8bef"),
    ("incorrect_code", "\u9a8c\u8bc1\u7801\u4e0d\u6b63\u786e"),
    ("incorrect_code", "\u8f93\u5165\u6709\u8bef"),
    ("incorrect_code", "incorrectcode"),
    ("incorrect_code", "invalidcode"),
)
_EMAIL_OTP_EXPIRED_TEXT_MARKERS = (
    ("expired_code", "\u9a8c\u8bc1\u7801\u5df2\u8fc7\u671f"),
    ("expired_code", "\u9a8c\u8bc1\u7801\u5931\u6548"),
    ("expired_code", "codeexpired"),
)
_EMAIL_OTP_REQUEST_AGAIN_TEXT_MARKERS = (
    ("request_again", "\u8bf7\u91cd\u65b0\u83b7\u53d6\u9a8c\u8bc1\u7801"),
    ("request_again", "\u8bf7\u83b7\u53d6\u65b0\u7684\u9a8c\u8bc1\u7801"),
    ("request_again", "requestanewcode"),
)
_CAPTCHA_TEXT_MARKERS = (
    ("slider_captcha", "\u8bf7\u62d6\u52a8\u6ed1\u5757"),
    ("slider_verification", "\u6ed1\u5757\u9a8c\u8bc1"),
    ("human_verification", "\u4eba\u673a\u9a8c\u8bc1"),
)
_CAPTCHA_DOM_SELECTORS = (
    ("captcha_frame", 'iframe[src*="captcha" i], iframe[src*="nocaptcha" i]'),
    ("captcha_control", '#nocaptcha, [class*="captcha" i], [id*="captcha" i]'),
)
_POST_OTP_UNUSUAL_LOGIN_MARKERS = (
    "\u767b\u5f55\u5f02\u5e38",
    "\u5f02\u5e38\u767b\u5f55",
    "unusuallogin",
    "verifyyouridentity",
)
_POST_OTP_ACCOUNT_SELECTION_MARKERS = (
    "\u9009\u62e9\u8d26\u53f7",
    "\u8bf7\u9009\u62e9\u8d26\u53f7",
    "\u9009\u62e9\u8d26\u6237",
    "chooseaccount",
    "selectaccount",
)
_POST_OTP_CONSENT_MARKERS = (
    "\u540c\u610f\u5e76\u7ee7\u7eed",
    "\u6388\u6743\u5e76\u7ee7\u7eed",
    "agreeandcontinue",
    "authorizeandcontinue",
)
_EMAIL_CODE_REQUEST_SUCCESS_MARKERS = (
    ("code_sent", "\u9a8c\u8bc1\u7801\u5df2\u53d1\u9001"),
    ("send_succeeded", "\u53d1\u9001\u6210\u529f"),
    ("check_email", "\u8bf7\u67e5\u6536"),
)
_EMAIL_CODE_REQUEST_COUNTDOWN_PATTERN = re.compile(
    r"(?:\u91cd\u65b0\u83b7\u53d6|\u518d\u6b21\u83b7\u53d6|request\s+another).{0,20}\d{1,3}\s*(?:\u79d2|s\b)"
    r"|\d{1,3}\s*(?:\u79d2|s\b).{0,20}(?:\u91cd\u65b0\u83b7\u53d6|\u518d\u6b21\u83b7\u53d6|request\s+another)",
    re.IGNORECASE,
)
_SECURITY_CHALLENGE_STATUSES = {
    "phone_binding_required",
    "security_verification_required",
    "verification_in_progress",
    "email_verification_required",
}
_EMAIL_OTP_POST_SUBMIT_REASON_CODES = frozenset(
    {
        "email_otp_post_submit_waiting",
        "email_otp_post_submit_navigation",
        "email_otp_post_submit_warm_authenticated",
        "email_otp_post_submit_phone_confirmation",
        "email_otp_post_submit_phone_binding_required",
        "email_otp_post_submit_phone_binding_ambiguous",
        "email_otp_post_submit_captcha",
        "email_otp_post_submit_slider",
        "email_otp_post_submit_unusual_login",
        "email_otp_post_submit_account_selection",
        "email_otp_post_submit_consent",
        "email_otp_post_submit_login_page",
        "email_otp_post_submit_qr_returned",
        "email_otp_post_submit_unknown_state",
        "email_otp_post_submit_timeout",
        "email_otp_post_submit_runtime_mismatch",
        "email_otp_post_submit_session_not_current",
        "email_otp_post_submit_frame_replaced",
        "email_otp_post_submit_warm_evidence_not_confirmed",
    }
)
_EMAIL_VALUE_PATTERN = re.compile(
    r"(?i)(?<![\w.+-])[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}(?![\w.-])"
)
_MASKED_EMAIL_PATTERN = re.compile(
    r"(?i)(?<![\w.+*-])[\w.+-]*\*+[\w.+*-]*@[\w.*-]+\.[a-z*]{2,}(?![\w.*-])"
)
_SIX_DIGIT_VALUE_PATTERN = re.compile(r"(?<!\d)\d{6}(?!\d)")
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(token|otp|code|cookie|session|auth)\b\s*[:=]\s*[^\s,;]+"
)
_HTTP_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_SENSITIVE_URL_KEY_PARTS = (
    "token",
    "ticket",
    "code",
    "auth",
    "session",
    "secret",
    "havana",
    "htoken",
)
_WORK_1688_BUYER_WORKSPACE_ROUTE_FAMILIES = {
    "/": "buyer_workspace_root_trace",
    "/home": "buyer_workspace_home",
    "/home/index.htm": "buyer_workspace_home_index",
    "/home/page/index.htm": "buyer_workspace_home_page_index",
}
_INVALID_PERCENT_ESCAPE_PATTERN = re.compile(r"%(?![0-9A-Fa-f]{2})")
_ENCODED_PATH_SEPARATOR_PATTERN = re.compile(r"%(?:2f|5c)", re.IGNORECASE)
_WORKSPACE_QUERY_KEY_CATEGORIES = {
    "spm": "navigation_attribution",
}
_WORKSPACE_QUERY_VALUE_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,192}")
_WORKSPACE_ROOT_TRACE_QUERY_KEY = "tracelog"
_WORKSPACE_ROOT_TRACE_QUERY_CATEGORY = "workspace_navigation_trace"
_WORKSPACE_ROOT_TRACE_VALUE_PATTERN = re.compile(r"[A-Za-z0-9]{25,64}")
_WORKSPACE_ROOT_BLANK_LOGIN_TRACE_VALUE = "login_target_is_blank_1688"
_WORKSPACE_ROOT_BLANK_LOGIN_TRACE_QUERY_CATEGORY = "workspace_blank_login_trace"
_WORKSPACE_ROOT_BLANK_LOGIN_TRACE_RULE_CATEGORY = (
    "buyer_workspace_root_blank_login_trace"
)


@dataclass(frozen=True, slots=True)
class _AuthRenderingDiagnostics:
    document_ready_state: str = "unavailable"
    body_present: bool = False
    body_child_count_bucket: str = "zero"
    visible_body_text_length_bucket: str = "empty"
    document_height_bucket: str = "unknown"
    visible_content_region: str = "unknown"
    buyer_workspace_title_heading_marker_count: int = 0
    authenticated_account_avatar_marker_count: int = 0
    authenticated_navigation_marker_count: int = 0
    order_dashboard_marker_count: int = 0
    login_challenge_marker_categories: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _WorkspacePathRule:
    canonical_path: str | None
    rule_category: str
    normalization_category: str
    accepted: bool = False
    workspace_error: bool = False


@dataclass(frozen=True, slots=True)
class _WorkspaceRouteRule:
    canonical_path: str | None
    rule_category: str
    normalization_category: str
    accepted: bool = False
    workspace_error: bool = False
    validated_query: str = ""
    allowlisted_query_key_categories: tuple[str, ...] = ()
    query_parameter_count: int = 0
    query_value_length_bucket: str = "none"
    query_value_character_class_category: str = "none"
    rejection_category: str = "rejected_unapproved_path"


@dataclass(frozen=True, slots=True)
class _ColdWorkspaceTarget:
    url: str
    host_category: str
    path_category: str
    query_present: bool
    allowlisted_query_key_categories: tuple[str, ...] = ()
    query_parameter_count: int = 0
    query_value_length_bucket: str = "none"
    query_value_character_class_category: str = "none"
    workspace_path_rule_category: str = "not_evaluated"
    workspace_path_normalization_category: str = "not_evaluated"


@dataclass(frozen=True, slots=True)
class _ColdWorkspaceEntryResult:
    pending_reason: str | None = None
    response_status_category: str = "not_requested"
    redirect_category: str = "not_applicable"


@dataclass(frozen=True, slots=True)
class _InitialLoginNavigationResult:
    terminal_failure_reason: str | None = None
    preserve_page_state: bool = False


@dataclass(frozen=True, slots=True)
class _InitialLoginPageState:
    category: str
    host_category: str
    path_category: str
    suppress_retry: bool
    retry_allowed: bool
    preserve_page_state: bool = False


@dataclass(frozen=True, slots=True)
class AuthPageDetection:
    status: AuthBrowserPublicStatus
    current_url: str
    qr_scanned: bool
    phone_confirmation_pending: bool
    reason: str
    qr_state_text: str | None = None
    security_challenge_detected: bool = False
    email_challenge_detected: bool = False
    challenge_evidence: tuple[str, ...] = ()
    page_title: str | None = None
    masked_email: str | None = None
    positive_evidence: tuple[str, ...] = ()
    url_host_category: str = "unknown"
    url_path_category: str = "unknown"
    url_query_present: bool = False
    url_security_token_redacted: bool = False
    workspace_path_rule_category: str = "not_applicable"
    workspace_path_normalization_category: str = "not_applicable"
    workspace_query_category: str = "none"
    workspace_query_parameter_count: int = 0
    workspace_query_value_length_bucket: str = "none"
    workspace_query_value_character_class_category: str = "none"
    title_category: str = "none"
    rendering: _AuthRenderingDiagnostics = field(
        default_factory=_AuthRenderingDiagnostics
    )
    cold_workspace_target: _ColdWorkspaceTarget | None = None
    cold_workspace_target_status_category: str = "not_evaluated"


@dataclass(frozen=True, slots=True)
class AuthBrowserStatusView:
    auth_session_id: int
    status: AuthBrowserPublicStatus
    screenshot_available: bool
    qr_expired: bool = False
    runtime_active: bool = False
    browser_process_ids: tuple[int, ...] = ()
    last_error: str | None = None
    current_url: str | None = None
    qr_scanned: bool = False
    phone_confirmation_pending: bool = False
    login_detection_reason: str | None = None
    pages_count: int = 0
    qr_state_text: str | None = None
    security_challenge_detected: bool = False
    email_challenge_detected: bool = False
    masked_email: str | None = None
    email_code_request_cooldown_seconds: int = 0
    post_otp_reason_code: str | None = None
    connect_engine: Literal["playwright", "raw_chrome"] = "playwright"
    interactive_display: str | None = None
    interactive_access_authorized: bool = False
    telegram_user_id: int | None = None
    profile_dir: str | None = None

    @property
    def error(self) -> str | None:
        return self.last_error


class AuthBrowserQrRefreshError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: AuthBrowserPublicStatus | None = None,
        last_error: str | None = None,
        recoverable: bool = False,
    ) -> None:
        self.code = str(code)
        self.status = status
        self.last_error = last_error
        self.recoverable = bool(recoverable)
        super().__init__(self.code)


class AuthBrowserEmailOtpError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: AuthBrowserPublicStatus | None = None,
        retry_after_seconds: int = 0,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        self.code = str(code)
        self.status = status
        self.retry_after_seconds = max(0, int(retry_after_seconds))
        self.diagnostics = dict(diagnostics or {})
        super().__init__(self.code)


class _AuthWorkspaceStabilizationStopped(RuntimeError):
    pass


@dataclass(slots=True)
class _AuthBrowserRuntime:
    auth_session_id: int
    telegram_user_id: int
    profile_dir: Path
    expires_at: datetime
    auth_public_id: str = "unknown"
    status: AuthBrowserPublicStatus = "waiting"
    screenshot_png: bytes | None = None
    qr_expired: bool = False
    error: str | None = None
    task: asyncio.Task[None] | None = None
    page: Any | None = None
    page_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stopping: bool = False
    current_url: str | None = None
    qr_scanned: bool = False
    phone_confirmation_pending: bool = False
    login_detection_reason: str | None = None
    pages_count: int = 0
    qr_state_text: str | None = None
    qr_scanned_seen: bool = False
    qr_scanned_at: datetime | None = None
    phone_confirm_attempted_at: datetime | None = None
    cold_verification_requested: bool = False
    cold_verification_in_progress: bool = False
    security_challenge_detected: bool = False
    email_challenge_detected: bool = False
    masked_email: str | None = None
    email_code_requested_at: datetime | None = None
    suppress_challenge_screenshots: bool = False
    post_otp_reason_code: str | None = None
    fresh_qr_navigation_in_progress: bool = False
    fresh_qr_last_requested_at: datetime | None = None
    cold_workspace_target: _ColdWorkspaceTarget | None = None
    workspace_recovery_reload_attempted: bool = False
    connect_engine: Literal["playwright", "raw_chrome"] = "playwright"
    interactive_display: str | None = None
    interactive_access_authorized: bool = False
    controller_retry_requested: asyncio.Event = field(default_factory=asyncio.Event)
    terminal_connected_owner_cleanup_requested: asyncio.Event = field(
        default_factory=asyncio.Event
    )


@dataclass(frozen=True, slots=True)
class _AuthPageInspection:
    page: Any
    detection: AuthPageDetection
    screenshot_png: bytes | None
    qr_expired: bool
    pages_count: int
    surface_classifications: tuple["_AuthSurfaceClassification", ...] = ()


@dataclass(frozen=True, slots=True)
class _AuthChatCapabilityProbeResult:
    outcome: Literal[
        "connected",
        "reauth_required",
        "security_challenge",
        "inconclusive",
    ]
    reason: str
    detection: AuthPageDetection | None = None
    preserve_probe_pages: bool = False


@dataclass(frozen=True, slots=True)
class _AuthChatCapabilityProbeObservation:
    core_seen: bool
    core_frame_live: bool
    body_readable: bool
    webim_dom_marker_present: bool
    visible_contenteditable_count: int
    input_count: int
    reason: str


@dataclass(frozen=True, slots=True)
class _AuthSurfaceClassification:
    surface_type: Literal["page", "frame"]
    host_category: str
    path_category: str
    title_category: str
    query_present: bool
    security_token_redacted: bool
    classification: AuthBrowserPublicStatus
    decision: str
    matched_markers: tuple[str, ...] = ()
    inspection_attempt: int = 1
    elapsed_time_bucket: str = "initial"
    page_or_frame_replacement_observed: bool = False
    rendering: _AuthRenderingDiagnostics = field(
        default_factory=_AuthRenderingDiagnostics
    )
    selected_final_reason: str = ""


@dataclass(frozen=True, slots=True)
class _EmailOtpSurfaceTarget:
    surface_type: Literal["page", "frame"]
    surface: Any
    request_control: Any | None = None
    otp_input: Any | None = None
    confirm_control: Any | None = None
    matched_markers: tuple[str, ...] = ()
    surface_identity: str = "unknown"
    surface_url: str = ""
    candidate_count: int = 0
    candidate_details: tuple[dict[str, Any], ...] = ()
    confirm_control_strategy: str = "not_selected"
    same_surface_candidate_count: int = 0
    submit_capable_candidate_count: int = 0


@dataclass(frozen=True, slots=True)
class _EmailCodeRequestState:
    control_values: tuple[str, ...]
    visible: bool
    enabled: bool
    bounding_box_exists: bool
    countdown_visible: bool
    success_markers: tuple[str, ...]
    captcha_markers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PhoneBindingSurfaceEvidence:
    surface_type: Literal["page", "frame"]
    surface_identity_category: str
    url_category: str
    heading_count: int
    control_count: int
    heading_tag: str
    heading_role: str
    heading_type: str
    heading_visible: bool
    heading_bounding_box_exists: bool
    control_tag: str
    control_role: str
    control_type: str
    control_visible: bool
    control_enabled: bool
    control_bounding_box_exists: bool
    control_actionable: bool
    control_target_category: str
    same_container: bool
    candidate_root_tag: str
    candidate_root_dom_depth: int
    nearest_common_ancestor_category: str
    same_form: bool
    form_conflict: bool
    node_sets_overlap: bool
    canonical_heading_count: int
    canonical_control_count: int
    account_header_hint_category: str
    detected: bool


@dataclass(frozen=True, slots=True)
class _CanonicalPhoneBindingSurfaceSet:
    surfaces: tuple[tuple[Literal["page", "frame"], Any, str], ...]
    raw_surface_count: int
    deduplicated_surface_count: int
    canonicalization_category: str


class User1688AuthBrowserBroker:
    def __init__(
        self,
        *,
        poll_interval_seconds: float = 4.0,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        interactive_connect_owner: Any | None = None,
        uc_connect_owner: Any | None = None,
    ) -> None:
        self._poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self._clock = clock or _utc_now
        self._sleep = sleep or asyncio.sleep
        if interactive_connect_owner is not None and uc_connect_owner is not None:
            raise ValueError("interactive_connect_owner_conflict")
        self._interactive_connect_owner = (
            interactive_connect_owner
            if interactive_connect_owner is not None
            else uc_connect_owner
        )
        self._runtimes: dict[int, _AuthBrowserRuntime] = {}
        self._profile_locks: dict[str, asyncio.Lock] = {}
        self._lock = asyncio.Lock()

    async def start(self, session: User1688AuthSessionView) -> AuthBrowserStatusView:
        profile_dir = _validated_profile_dir(session)
        lifecycle_lock = await self._profile_lifecycle_lock(profile_dir)
        async with lifecycle_lock:
            now = self._clock(); current = await self._guarded_transition(session, None, now, allow_elapsed=True)
            if current is None: return AuthBrowserStatusView(auth_session_id=session.id, status="stale_runtime", screenshot_available=False, last_error="auth_session_no_longer_active")
            session = current
            async with self._lock:
                self._prune_finished_locked()
                existing = self._runtimes.get(session.id)
                if existing is not None and (
                    _runtime_is_active(existing) or existing.status in {"connected", "failed"}
                ):
                    return _runtime_view(existing)

            await self._stop_profile_runtimes(profile_dir, exclude_session_id=session.id)
            async with self._lock:
                stale = self._runtimes.get(session.id)
                if stale is not None and not _runtime_is_active(stale):
                    self._runtimes.pop(session.id, None)
                return self._spawn_runtime_locked(session, profile_dir)

    async def get_runtime_state(self, session: User1688AuthSessionView) -> AuthBrowserStatusView:
        async with self._lock:
            self._prune_finished_locked()
            runtime = self._runtimes.get(session.id)
            runtime_unavailable = runtime is None or (
                not _runtime_is_active(runtime) and runtime.status not in {"connected", "failed"}
            )
            if runtime is not None:
                view = _runtime_view(runtime, now=self._clock())
            else:
                view = AuthBrowserStatusView(
                    auth_session_id=session.id,
                    status=_status_from_db_session(session),
                    screenshot_available=False,
                    last_error=session.last_error,
                    post_otp_reason_code=_safe_post_otp_reason_code(session.last_error),
                )
        process_ids = await _profile_process_ids(session.telegram_user_id)
        if runtime_unavailable and process_ids and view.status not in {"connected", "failed"}:
            view = replace(
                view,
                status="stale_runtime",
                last_error="auth_runtime_missing_profile_busy",
                login_detection_reason="auth_runtime_missing_profile_busy",
            )
        return replace(view, browser_process_ids=process_ids)

    async def check_login_for_session(
        self,
        session: User1688AuthSessionView,
        *,
        allow_start_if_missing: bool = True,
        read_only_reinspection: bool = False,
    ) -> AuthBrowserStatusView:
        async with self._lock:
            self._prune_finished_locked()
            runtime = self._runtimes.get(session.id)
            if runtime is None:
                runtime_status = None
                runtime_active = False
                page = None
                cold_verification_requested = False
            else:
                runtime_status = runtime.status
                runtime_active = _runtime_is_active(runtime)
                page = runtime.page
                cold_verification_requested = runtime.cold_verification_requested
            runtime_object_current = self._runtimes.get(session.id) is runtime
            page_live = bool(page is not None and _auth_page_is_live(page))

        _log_auth_event(
            "manual_check_requested",
            runtime=runtime,
            session=session,
            runtime_active=runtime_active,
            runtime_status=runtime_status,
            cold_verification_requested=cold_verification_requested,
            page_present=page is not None,
            page_live=page_live,
            runtime_object_current=runtime_object_current,
            read_only_reinspection=bool(read_only_reinspection),
        )

        if runtime is None or (not runtime_active and runtime_status not in {"connected", "failed"}):
            status = await self.get_runtime_state(session)
            if status.status in {"connected", "failed", "stale_runtime"}:
                return status
            return (
                await self.start(session)
                if allow_start_if_missing
                else status
            )
        if not await self._manual_check_runtime_is_current(session, runtime):
            _log_auth_event(
                "manual_check_revalidation_failed",
                runtime=runtime,
                session=session,
                reason="auth_session_no_longer_active",
            )
            return replace(
                await self.get_runtime_state(session),
                status="stale_runtime",
                last_error="auth_session_no_longer_active",
                login_detection_reason="auth_session_no_longer_active",
            )
        if runtime_status == "connected":
            return await self.get_runtime_state(session)
        if runtime.connect_engine == "raw_chrome" and page is None:
            # The human-only Chrome is deliberately not controller-attached.
            # This explicit user action asks its owner to close the manual browser
            # and run the existing post-login verifier. GET status polling never
            # sets this event and therefore never touches the visible page.
            await self._set_runtime(
                runtime,
                status="verification_in_progress",
                error=None,
                login_detection_reason="manual_verification_handoff_requested",
                security_challenge_detected=False,
            )
            runtime.controller_retry_requested.set()
            return await self.get_runtime_state(session)
        if cold_verification_requested:
            _log_auth_event(
                "duplicate_cold_verification_suppressed",
                runtime=runtime,
                session=session,
                trigger="manual_check",
            )
            return await self.get_runtime_state(session)
        if page is None:
            return await self.get_runtime_state(session)

        async with runtime.page_lock:
            if not await self._manual_check_runtime_is_current(session, runtime):
                _log_auth_event(
                    "manual_check_revalidation_failed",
                    runtime=runtime,
                    session=session,
                    reason="auth_session_no_longer_active",
                )
                return replace(
                    await self.get_runtime_state(session),
                    status="stale_runtime",
                    last_error="auth_session_no_longer_active",
                    login_detection_reason="auth_session_no_longer_active",
                )
            async with self._lock:
                runtime_matches = (
                    self._runtimes.get(session.id) is runtime
                    and runtime.page is page
                    and not runtime.stopping
                    and not runtime.cold_verification_requested
                )
            if not runtime_matches:
                return await self.get_runtime_state(session)
            try:
                inspection = await self._inspect_runtime_context(
                    runtime,
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=runtime.qr_scanned_seen,
                    capture_screenshot=not runtime.suppress_challenge_screenshots,
                )
            except AuthBrowserQrRefreshError as exc:
                if exc.code != "auth_session_not_current":
                    raise
                return replace(
                    await self.get_runtime_state(session),
                    status="stale_runtime",
                    last_error="auth_session_no_longer_active",
                    login_detection_reason="auth_session_no_longer_active",
                )
            await _log_auth_inspection(runtime, "manual_check_warm_inspection", inspection)
            if inspection.detection.status == "connected" and inspection.page is not page:
                await self._set_runtime_page(runtime, inspection.page)
            if (
                runtime.connect_engine == "raw_chrome"
                and not read_only_reinspection
                and _auth_chat_capability_probe_is_eligible(inspection.detection)
            ):
                probe_result = await self._run_auth_chat_capability_probe(
                    runtime,
                    inspection.page,
                )
                if not await self._manual_check_runtime_is_current(session, runtime):
                    return replace(
                        await self.get_runtime_state(session),
                        status="stale_runtime",
                        last_error="auth_session_no_longer_active",
                        login_detection_reason="auth_session_no_longer_active",
                    )
                await self._apply_auth_chat_capability_probe_result(
                    runtime,
                    probe_result,
                )
                return await self.get_runtime_state(session)
            post_otp_reason_override = await _retained_phone_binding_reason_override(
                runtime,
                page,
                inspection,
            )
            authenticated_candidate = await self._apply_page_detection(
                runtime,
                detection=inspection.detection,
                screenshot_png=inspection.screenshot_png,
                qr_expired=inspection.qr_expired,
                pages_count=inspection.pages_count,
                post_otp_reason_override=post_otp_reason_override,
            )
            explicit_raw_workspace_check = (
                runtime.connect_engine == "raw_chrome"
                and _is_explicit_manual_workspace_verification_surface(
                    inspection.detection.current_url
                )
            )
            if (
                not authenticated_candidate
                and not read_only_reinspection
                and (runtime.qr_scanned_seen or explicit_raw_workspace_check)
                and inspection.detection.status not in _SECURITY_CHALLENGE_STATUSES
                and inspection.detection.status != "workspace_verification_pending"
                and runtime.status not in _SECURITY_CHALLENGE_STATUSES
            ):
                try:
                    await self._verify_post_confirm_login(
                        runtime,
                        inspection.page,
                        allow_workspace_navigation=explicit_raw_workspace_check,
                    )
                except AuthBrowserQrRefreshError as exc:
                    if exc.code != "auth_session_not_current":
                        raise
                    return replace(
                        await self.get_runtime_state(session),
                        status="stale_runtime",
                        last_error="auth_session_no_longer_active",
                        login_detection_reason="auth_session_no_longer_active",
                    )
        return await self.get_runtime_state(session)

    async def check_workspace_for_session(
        self,
        session: User1688AuthSessionView,
    ) -> AuthBrowserStatusView:
        return await self.check_login_for_session(
            session,
            allow_start_if_missing=False,
            read_only_reinspection=True,
        )

    async def _run_auth_chat_capability_probe(
        self,
        runtime: _AuthBrowserRuntime,
        page: Any,
    ) -> _AuthChatCapabilityProbeResult:
        """Use only the already controlled raw-Chrome context; never a sender."""
        del runtime
        return await _probe_authenticated_1688_chat_capability(
            page,
            sleep=self._sleep,
        )

    async def _apply_auth_chat_capability_probe_result(
        self,
        runtime: _AuthBrowserRuntime,
        result: _AuthChatCapabilityProbeResult,
    ) -> None:
        if result.outcome == "connected":
            now = _as_utc(self._clock()) or _utc_now()
            transition = await self._guarded_transition(
                runtime,
                mark_auth_session_connected,
                now,
                runtime_owned=True,
                completed_at=now,
                production_verified=True,
            )
            if transition is None or not bool(getattr(transition, "applied", False)):
                await self._set_runtime(
                    runtime,
                    status="stale_runtime",
                    error="auth_session_no_longer_active",
                    login_detection_reason="auth_session_no_longer_active",
                    cold_verification_requested=False,
                )
                return
            if runtime.connect_engine == "raw_chrome":
                if not await self._mark_current_raw_chrome_runtime_connected(
                    runtime
                ):
                    return
            else:
                await self._set_runtime(
                    runtime,
                    status="connected",
                    error=None,
                    login_detection_reason="authenticated_chat_capability_verified",
                    cold_verification_requested=False,
                    security_challenge_detected=False,
                    email_challenge_detected=False,
                )
            _log_auth_event(
                "authenticated_chat_capability_probe_result",
                runtime=runtime,
                outcome="connected",
                reason=result.reason,
            )
            return

        if result.outcome == "reauth_required":
            now = _as_utc(self._clock()) or _utc_now()
            transition = await self._guarded_transition(
                runtime,
                mark_auth_session_waiting_for_login,
                now,
                runtime_owned=True,
                used_at=now,
                last_error="chat_capability_reauth_required",
            )
            if transition is None or not bool(getattr(transition, "applied", False)):
                await self._set_runtime(
                    runtime,
                    status="stale_runtime",
                    error="auth_session_no_longer_active",
                    login_detection_reason="auth_session_no_longer_active",
                    cold_verification_requested=False,
                )
                return
            await self._set_runtime(
                runtime,
                status="login_required",
                error=None,
                login_detection_reason="chat_capability_reauth_required",
                cold_verification_requested=False,
                security_challenge_detected=False,
                email_challenge_detected=False,
            )
            _log_auth_event(
                "authenticated_chat_capability_probe_result",
                runtime=runtime,
                outcome="reauth_required",
                reason=result.reason,
            )
            return

        if result.outcome == "security_challenge" and result.detection is not None:
            await self._apply_page_detection(
                runtime,
                detection=result.detection,
                screenshot_png=None,
                qr_expired=False,
                pages_count=max(1, runtime.pages_count),
            )
            _log_auth_event(
                "authenticated_chat_capability_probe_result",
                runtime=runtime,
                outcome="security_challenge",
                reason=result.reason,
            )
            return

        await self._set_runtime(
            runtime,
            status="workspace_verification_pending",
            error=None,
            login_detection_reason="chat_capability_inconclusive",
            cold_verification_requested=False,
        )
        _log_auth_event(
            "authenticated_chat_capability_probe_result",
            runtime=runtime,
            outcome="inconclusive",
            reason=result.reason,
        )

    async def _mark_current_raw_chrome_runtime_connected(
        self,
        runtime: _AuthBrowserRuntime,
    ) -> bool:
        """Publish a terminal WebIM result and ask only its owner to finalize."""
        async with self._lock:
            if (
                self._runtimes.get(runtime.auth_session_id) is not runtime
                or runtime.stopping
                or runtime.connect_engine != "raw_chrome"
            ):
                return False
            runtime.status = "connected"
            runtime.error = None
            runtime.login_detection_reason = "authenticated_chat_capability_verified"
            runtime.cold_verification_requested = False
            runtime.security_challenge_detected = False
            runtime.email_challenge_detected = False
            runtime.terminal_connected_owner_cleanup_requested.set()
            return True

    async def _current_raw_chrome_runtime_requested_terminal_cleanup(
        self,
        runtime: _AuthBrowserRuntime,
    ) -> bool:
        async with self._lock:
            return bool(
                self._runtimes.get(runtime.auth_session_id) is runtime
                and not runtime.stopping
                and runtime.connect_engine == "raw_chrome"
                and runtime.status == "connected"
                and runtime.terminal_connected_owner_cleanup_requested.is_set()
            )

    async def _manual_check_runtime_is_current(
        self,
        session: User1688AuthSessionView,
        runtime: _AuthBrowserRuntime,
    ) -> bool:
        try:
            expected_profile = _validated_profile_dir(session)
        except (AttributeError, TypeError, ValueError):
            return False
        async with self._lock:
            runtime_matches = (
                self._runtimes.get(session.id) is runtime
                and runtime.auth_session_id == session.id
                and runtime.telegram_user_id == session.telegram_user_id
                and runtime.profile_dir == expected_profile
                and not runtime.stopping
            )
        if not runtime_matches:
            return False
        if await self._guarded_transition(
            runtime,
            None,
            _as_utc(self._clock()) or _utc_now(),
            runtime_owned=True,
        ) is None:
            return False
        async with self._lock:
            return (
                self._runtimes.get(session.id) is runtime
                and runtime.auth_session_id == session.id
                and runtime.telegram_user_id == session.telegram_user_id
                and runtime.profile_dir == expected_profile
                and not runtime.stopping
            )

    async def _workspace_stabilization_runtime_is_current(
        self,
        runtime: _AuthBrowserRuntime,
        *,
        allow_cold_verification: bool = False,
    ) -> bool:
        async with self._lock:
            task = runtime.task
            runtime_matches = (
                self._runtimes.get(runtime.auth_session_id) is runtime
                and task is not None
                and not task.done()
                and not runtime.stopping
                and runtime.status not in {"connected", "failed"}
                and (
                    allow_cold_verification
                    or not runtime.cold_verification_requested
                )
            )
        if not runtime_matches:
            return False
        if await self._guarded_transition(
            runtime,
            None,
            _as_utc(self._clock()) or _utc_now(),
            runtime_owned=True,
        ) is None:
            return False
        async with self._lock:
            task = runtime.task
            return (
                self._runtimes.get(runtime.auth_session_id) is runtime
                and task is not None
                and not task.done()
                and not runtime.stopping
                and runtime.status not in {"connected", "failed"}
                and (
                    allow_cold_verification
                    or not runtime.cold_verification_requested
                )
            )

    async def _inspect_runtime_context(
        self,
        runtime: _AuthBrowserRuntime,
        primary_page: Any,
        *,
        auth_flow_started: bool,
        qr_scanned_seen: bool,
        capture_screenshot: bool = True,
        email_otp_action: bool = False,
        allow_cold_verification: bool = False,
    ) -> _AuthPageInspection:
        async def inspect_with_existing_stabilization(
            page: Any,
        ) -> _AuthPageInspection:
            return await _inspect_auth_context_pages(
                page,
                auth_flow_started=auth_flow_started,
                qr_scanned_seen=qr_scanned_seen,
                sleep=self._sleep,
                capture_screenshot=capture_screenshot,
                revalidate_stabilization=lambda: (
                    self._workspace_stabilization_runtime_is_current(
                        runtime,
                        allow_cold_verification=allow_cold_verification,
                    )
                ),
            )

        try:
            inspection = await inspect_with_existing_stabilization(primary_page)
            if _work_1688_workspace_recovery_reload_eligible(inspection):
                recovery_result = await self._attempt_workspace_recovery_reload(
                    runtime,
                    inspection,
                    allow_cold_verification=allow_cold_verification,
                )
                if recovery_result == "reloaded":
                    inspection = await inspect_with_existing_stabilization(
                        inspection.page
                    )
                    if _work_1688_workspace_recovery_reload_eligible(inspection):
                        _log_auth_event(
                            "workspace_recovery_reload_exhausted",
                            runtime=runtime,
                            **_workspace_recovery_reload_log_fields(
                                inspection,
                                reload_attempt_count_category="one",
                                result_category="workspace_still_incomplete",
                            ),
                        )
            return inspection
        except _AuthWorkspaceStabilizationStopped as exc:
            if email_otp_action:
                raise AuthBrowserEmailOtpError(
                    "auth_session_not_current",
                    status=runtime.status,
                ) from exc
            raise AuthBrowserQrRefreshError(
                "auth_session_not_current",
                status=runtime.status,
            ) from exc

    async def _attempt_workspace_recovery_reload(
        self,
        runtime: _AuthBrowserRuntime,
        inspection: _AuthPageInspection,
        *,
        allow_cold_verification: bool,
    ) -> Literal["reloaded", "failed", "suppressed"]:
        _log_auth_event(
            "workspace_recovery_reload_eligible",
            runtime=runtime,
            **_workspace_recovery_reload_log_fields(
                inspection,
                reload_attempt_count_category="none",
                result_category="eligible",
            ),
        )
        if not await self._workspace_stabilization_runtime_is_current(
            runtime,
            allow_cold_verification=allow_cold_verification,
        ):
            _log_auth_event(
                "workspace_recovery_reload_suppressed",
                runtime=runtime,
                **_workspace_recovery_reload_log_fields(
                    inspection,
                    reload_attempt_count_category="none",
                    reason_category="runtime_not_current",
                    result_category="suppressed",
                ),
            )
            return "suppressed"

        recovery_page = inspection.page
        suppression_reason = "runtime_or_page_not_current"
        claimed = False
        async with self._lock:
            primary_page = runtime.page
            runtime_matches = (
                self._runtimes.get(runtime.auth_session_id) is runtime
                and primary_page is not None
                and not runtime.stopping
                and runtime.status not in {"connected", "failed"}
                and (
                    allow_cold_verification
                    or not runtime.cold_verification_requested
                )
            )
            recovery_page_owned = bool(
                runtime_matches
                and _auth_page_is_live(recovery_page)
                and any(
                    _same_playwright_surface(candidate, recovery_page)
                    for candidate in _live_auth_context_pages(primary_page)
                )
            )
            if runtime.workspace_recovery_reload_attempted:
                suppression_reason = "reload_already_attempted"
            elif runtime_matches and recovery_page_owned:
                runtime.workspace_recovery_reload_attempted = True
                claimed = True

        if not claimed:
            _log_auth_event(
                "workspace_recovery_reload_suppressed",
                runtime=runtime,
                **_workspace_recovery_reload_log_fields(
                    inspection,
                    reload_attempt_count_category=(
                        "one"
                        if runtime.workspace_recovery_reload_attempted
                        else "none"
                    ),
                    reason_category=suppression_reason,
                    result_category="suppressed",
                ),
            )
            return "suppressed"

        _log_auth_event(
            "workspace_recovery_reload_started",
            runtime=runtime,
            **_workspace_recovery_reload_log_fields(
                inspection,
                reload_attempt_count_category="one",
                result_category="started",
            ),
        )
        try:
            await _reload_workspace_page_once(recovery_page)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log_auth_event(
                "workspace_recovery_reload_failed",
                runtime=runtime,
                **_workspace_recovery_reload_log_fields(
                    inspection,
                    reload_attempt_count_category="one",
                    reason_category="reload_exception",
                    result_category="failed_closed",
                ),
            )
            return "failed"

        if not await self._workspace_stabilization_runtime_is_current(
            runtime,
            allow_cold_verification=allow_cold_verification,
        ):
            raise _AuthWorkspaceStabilizationStopped(
                "auth session or runtime is no longer current"
            )
        _log_auth_event(
            "workspace_recovery_reload_completed",
            runtime=runtime,
            **_workspace_recovery_reload_log_fields(
                inspection,
                reload_attempt_count_category="one",
                result_category="reload_completed",
            ),
        )
        return "reloaded"

    async def request_email_verification_code_for_session(
        self,
        session: User1688AuthSessionView,
    ) -> AuthBrowserStatusView:
        runtime: _AuthBrowserRuntime | None = None
        diagnostics: dict[str, Any] = {
            "selected_frame_identity": "not_selected",
            "selected_surface_url": "",
            "matched_marker_names": (),
            "candidate_count": 0,
            "candidate_details": (),
            "click_attempted": False,
            "post_click_state": "not_started",
        }
        try:
            runtime, page = await self._require_live_email_otp_runtime(session)
            async with runtime.page_lock:
                await self._revalidate_email_otp_runtime(runtime, page)
                inspection = await self._inspect_runtime_context(
                    runtime,
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=runtime.qr_scanned_seen,
                    capture_screenshot=not runtime.suppress_challenge_screenshots,
                    email_otp_action=True,
                )
                diagnostics.update(
                    page_url=inspection.detection.current_url,
                    matched_marker_names=inspection.detection.challenge_evidence,
                )
                await _log_auth_inspection(
                    runtime,
                    "email_code_request_inspection",
                    inspection,
                )
                await self._apply_page_detection(
                    runtime,
                    detection=inspection.detection,
                    screenshot_png=inspection.screenshot_png,
                    qr_expired=inspection.qr_expired,
                    pages_count=inspection.pages_count,
                )
                if inspection.detection.status != "email_verification_required":
                    raise AuthBrowserEmailOtpError(
                        "email_code_challenge_not_current",
                        status=runtime.status,
                    )

                now = _as_utc(self._clock()) or _utc_now()
                retry_after = _email_code_cooldown_remaining(runtime, now=now)
                if retry_after > 0:
                    raise AuthBrowserEmailOtpError(
                        "email_code_cooldown_active",
                        status=runtime.status,
                        retry_after_seconds=retry_after,
                    )

                target = await _resolve_email_otp_surface_target(page, action="request_code")
                diagnostics.update(
                    selected_frame_identity=target.surface_identity,
                    selected_surface_url=target.surface_url,
                    matched_marker_names=target.matched_markers,
                    candidate_count=target.candidate_count,
                    candidate_details=target.candidate_details,
                )
                if target.request_control is None:
                    raise AuthBrowserEmailOtpError(
                        "email_code_control_not_found",
                        status=runtime.status,
                    )
                if target.surface_type == "frame" and not _auth_frame_is_live(target.surface):
                    raise AuthBrowserEmailOtpError(
                        "email_code_frame_detached",
                        status=runtime.status,
                    )
                before = await _email_code_request_state(target)
                if not before.visible or not before.bounding_box_exists:
                    raise AuthBrowserEmailOtpError(
                        "email_code_control_not_visible",
                        status=runtime.status,
                    )
                if not before.enabled:
                    raise AuthBrowserEmailOtpError(
                        "email_code_control_disabled",
                        status=runtime.status,
                    )
                await self._revalidate_email_otp_runtime(runtime, page)
                diagnostics["click_attempted"] = True
                try:
                    await target.request_control.click(timeout=3_000)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    reason = (
                        "email_code_frame_detached"
                        if target.surface_type == "frame" and not _auth_frame_is_live(target.surface)
                        else "email_code_click_failed"
                    )
                    raise AuthBrowserEmailOtpError(reason, status=runtime.status) from None

                post_click_state = await _confirm_email_code_request(
                    target,
                    before=before,
                    sleep=self._sleep,
                )
                diagnostics["post_click_state"] = post_click_state
                if post_click_state == "frame_detached":
                    raise AuthBrowserEmailOtpError(
                        "email_code_frame_detached",
                        status=runtime.status,
                    )
                if post_click_state == "captcha_detected":
                    raise AuthBrowserEmailOtpError(
                        "email_code_captcha_detected",
                        status=runtime.status,
                    )
                if post_click_state == "not_confirmed":
                    raise AuthBrowserEmailOtpError(
                        "email_code_click_not_confirmed",
                        status=runtime.status,
                    )

                await self._revalidate_email_otp_runtime(runtime, page)
                confirmed_at = _as_utc(self._clock()) or _utc_now()
                await self._set_runtime(runtime, email_code_requested_at=confirmed_at)
                _log_auth_event(
                    "email_code_request_diagnostic",
                    runtime=runtime,
                    **diagnostics,
                    final_reason_code="email_code_requested_confirmed",
                )
        except AuthBrowserEmailOtpError as exc:
            diagnostics.update(exc.diagnostics)
            _log_auth_event(
                "email_code_request_diagnostic",
                runtime=runtime,
                session=session,
                log_level=logging.WARNING,
                **diagnostics,
                final_reason_code=exc.code,
            )
            raise
        return await self.get_runtime_state(session)

    async def submit_email_verification_code_for_session(
        self,
        session: User1688AuthSessionView,
        otp_code: str,
    ) -> AuthBrowserStatusView:
        code_value = str(otp_code or "")
        otp_code = ""
        if re.fullmatch(r"[0-9]{6}", code_value) is None:
            code_value = ""
            raise AuthBrowserEmailOtpError("email_otp_invalid")

        runtime: _AuthBrowserRuntime | None = None
        target: _EmailOtpSurfaceTarget | None = None
        filled_input: Any | None = None
        filled = False
        confirmed = False
        post_submit_status: AuthBrowserStatusView | None = None
        diagnostics: dict[str, Any] = {
            "selected_surface": False,
            "selected_frame_identity": "not_selected",
            "selected_surface_url": "",
            "candidate_count": 0,
            "candidate_details": (),
            "fill_attempted": False,
            "click_attempted": False,
            "post_click_evidence_category": "not_started",
            "same_surface_candidate_count": 0,
            "submit_capable_candidate_count": 0,
            "selected_control_strategy": "not_selected",
        }
        try:
            runtime, page = await self._require_live_email_otp_runtime(
                session,
                reason_prefix="email_otp",
            )
            async with runtime.page_lock:
                await self._revalidate_email_otp_runtime(
                    runtime,
                    page,
                    reason_prefix="email_otp",
                )
                inspection = await self._inspect_runtime_context(
                    runtime,
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=runtime.qr_scanned_seen,
                    capture_screenshot=not runtime.suppress_challenge_screenshots,
                    email_otp_action=True,
                )
                await _log_auth_inspection(
                    runtime,
                    "email_code_submit_inspection",
                    inspection,
                )
                await self._apply_page_detection(
                    runtime,
                    detection=inspection.detection,
                    screenshot_png=inspection.screenshot_png,
                    qr_expired=inspection.qr_expired,
                    pages_count=inspection.pages_count,
                )
                if inspection.detection.status != "email_verification_required":
                    raise AuthBrowserEmailOtpError(
                        "email_otp_challenge_not_current",
                        status=runtime.status,
                    )

                target = await _resolve_email_otp_surface_target(page, action="submit_code")
                diagnostics.update(
                    selected_frame_identity=target.surface_identity,
                    selected_surface_url=target.surface_url,
                    matched_marker_names=target.matched_markers,
                    candidate_count=target.candidate_count,
                    candidate_details=target.candidate_details,
                    same_surface_candidate_count=target.same_surface_candidate_count,
                    submit_capable_candidate_count=target.submit_capable_candidate_count,
                    selected_control_strategy=target.confirm_control_strategy,
                    selected_surface=True,
                )
                target = await self._revalidate_email_otp_target(
                    runtime,
                    page,
                    session,
                    target,
                )
                filled_input = target.otp_input
                diagnostics["fill_attempted"] = True
                await self._set_runtime(runtime, suppress_challenge_screenshots=True)
                try:
                    assert target.otp_input is not None
                    await target.otp_input.fill(code_value, timeout=3_000)
                    filled = True
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise AuthBrowserEmailOtpError(
                        "email_otp_fill_failed",
                        status=runtime.status,
                    ) from None

                target = await self._revalidate_email_otp_target(
                    runtime,
                    page,
                    session,
                    target,
                )
                confirmation_strategy = target.confirm_control_strategy
                submitted_surface_type = target.surface_type
                submitted_frame_id = (
                    id(target.surface) if target.surface_type == "frame" else None
                )
                diagnostics["click_attempted"] = True
                try:
                    assert target.confirm_control is not None
                    await target.confirm_control.click(timeout=3_000)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise AuthBrowserEmailOtpError(
                        "email_otp_confirm_click_failed",
                        status=runtime.status,
                    ) from None

                result_code, evidence_category = await self._confirm_email_otp_submission(
                    runtime,
                    page,
                    session,
                )
                diagnostics["post_click_evidence_category"] = evidence_category
                if result_code != "email_otp_submitted_confirmed":
                    raise AuthBrowserEmailOtpError(
                        result_code,
                        status=runtime.status,
                    )
                confirmed = True
                target = None
                filled_input = None
                post_submit_status = await self._reconcile_email_otp_post_submit(
                    runtime,
                    page,
                    session,
                    confirmation_strategy=confirmation_strategy,
                    submitted_surface_type=submitted_surface_type,
                    submitted_frame_id=submitted_frame_id,
                )

            _log_auth_event(
                "email_otp_submit_diagnostic",
                runtime=runtime,
                session=session,
                **diagnostics,
                final_reason_code="email_otp_submitted_confirmed",
            )
            return post_submit_status or await self.get_runtime_state(session)
        except AuthBrowserEmailOtpError as exc:
            diagnostics.update(exc.diagnostics)
            _log_auth_event(
                "email_otp_submit_diagnostic",
                runtime=runtime,
                session=session,
                log_level=logging.WARNING,
                **diagnostics,
                final_reason_code=exc.code,
            )
            raise
        finally:
            code_value = ""
            otp_code = ""
            if filled and not confirmed and filled_input is not None:
                try:
                    await filled_input.fill("", timeout=1_000)
                except Exception:
                    pass
            if runtime is not None:
                await self._set_runtime(runtime, suppress_challenge_screenshots=False)

    async def _require_live_email_otp_runtime(
        self,
        session: User1688AuthSessionView,
        *,
        reason_prefix: Literal["email_code", "email_otp"] = "email_code",
    ) -> tuple[_AuthBrowserRuntime, Any]:
        try:
            profile_dir = _validated_profile_dir(session)
        except ValueError:
            raise AuthBrowserEmailOtpError(f"{reason_prefix}_profile_mismatch") from None

        async with self._lock:
            self._prune_finished_locked()
            runtime = self._runtimes.get(session.id)
            if runtime is None:
                raise AuthBrowserEmailOtpError(f"{reason_prefix}_runtime_mismatch")
            if runtime.connect_engine == "raw_chrome":
                raise AuthBrowserEmailOtpError(
                    f"{reason_prefix}_manual_interaction_required",
                    status=runtime.status,
                )
            page = runtime.page
            profile_matches = (
                runtime.telegram_user_id == session.telegram_user_id
                and runtime.profile_dir == profile_dir
            )
            runtime_valid = (
                profile_matches
                and _runtime_is_active(runtime)
                and page is not None
                and not runtime.stopping
                and not runtime.cold_verification_requested
                and runtime.status not in {"connected", "failed"}
            )
        if not profile_matches:
            raise AuthBrowserEmailOtpError(
                f"{reason_prefix}_profile_mismatch",
                status=runtime.status,
            )
        if not runtime_valid:
            raise AuthBrowserEmailOtpError(
                f"{reason_prefix}_runtime_mismatch",
                status=runtime.status,
            )
        if await self._guarded_transition(
            runtime,
            None,
            _as_utc(self._clock()) or _utc_now(),
            runtime_owned=True,
        ) is None:
            raise AuthBrowserEmailOtpError(f"{reason_prefix}_session_not_current")
        return runtime, page

    async def _revalidate_email_otp_runtime(
        self,
        runtime: _AuthBrowserRuntime,
        page: Any,
        *,
        reason_prefix: Literal["email_code", "email_otp"] = "email_code",
    ) -> None:
        async with self._lock:
            runtime_matches = (
                self._runtimes.get(runtime.auth_session_id) is runtime
                and runtime.page is page
                and not runtime.stopping
                and not runtime.cold_verification_requested
            )
        if not runtime_matches:
            raise AuthBrowserEmailOtpError(f"{reason_prefix}_runtime_mismatch")
        if await self._guarded_transition(
            runtime,
            None,
            _as_utc(self._clock()) or _utc_now(),
            runtime_owned=True,
        ) is None:
            raise AuthBrowserEmailOtpError(f"{reason_prefix}_session_not_current")

    async def _revalidate_email_otp_target(
        self,
        runtime: _AuthBrowserRuntime,
        page: Any,
        session: User1688AuthSessionView,
        target: _EmailOtpSurfaceTarget,
    ) -> _EmailOtpSurfaceTarget:
        await self._revalidate_email_otp_runtime(
            runtime,
            page,
            reason_prefix="email_otp",
        )
        try:
            expected_profile = _validated_profile_dir(session)
        except ValueError:
            raise AuthBrowserEmailOtpError("email_otp_profile_mismatch") from None
        if runtime.auth_session_id != session.id:
            raise AuthBrowserEmailOtpError(
                "email_otp_runtime_mismatch",
                status=runtime.status,
            )
        if (
            runtime.telegram_user_id != session.telegram_user_id
            or runtime.profile_dir != expected_profile
        ):
            raise AuthBrowserEmailOtpError(
                "email_otp_profile_mismatch",
                status=runtime.status,
            )
        if target.surface_type == "frame" and not _auth_frame_is_live(target.surface):
            raise AuthBrowserEmailOtpError(
                "email_otp_frame_detached",
                status=runtime.status,
            )

        captcha = await _email_otp_context_captcha_evidence(page)
        if captcha:
            raise AuthBrowserEmailOtpError(
                "email_otp_captcha_detected",
                status=runtime.status,
                diagnostics={"matched_marker_names": captcha},
            )
        refreshed = await _resolve_email_otp_surface_target(page, action="submit_code")
        if refreshed.surface is not target.surface:
            raise AuthBrowserEmailOtpError(
                "email_otp_surface_not_found",
                status=runtime.status,
                diagnostics={
                    "selected_frame_identity": refreshed.surface_identity,
                    "selected_surface_url": refreshed.surface_url,
                },
            )
        return refreshed

    async def _confirm_email_otp_submission(
        self,
        runtime: _AuthBrowserRuntime,
        page: Any,
        session: User1688AuthSessionView,
    ) -> tuple[str, str]:
        for delay_seconds in _EMAIL_OTP_SUBMIT_CONFIRM_DELAYS_SECONDS:
            if delay_seconds > 0:
                await self._sleep(delay_seconds)
            await self._revalidate_email_otp_runtime(
                runtime,
                page,
                reason_prefix="email_otp",
            )
            try:
                expected_profile = _validated_profile_dir(session)
            except ValueError:
                raise AuthBrowserEmailOtpError("email_otp_profile_mismatch") from None
            if runtime.auth_session_id != session.id:
                raise AuthBrowserEmailOtpError(
                    "email_otp_runtime_mismatch",
                    status=runtime.status,
                )
            if (
                runtime.telegram_user_id != session.telegram_user_id
                or runtime.profile_dir != expected_profile
            ):
                raise AuthBrowserEmailOtpError(
                    "email_otp_profile_mismatch",
                    status=runtime.status,
                )

            captcha = await _email_otp_context_captcha_evidence(page)
            if captcha:
                return "email_otp_captcha_detected", "captcha_detected"
            rejection_code, rejection_category = await _email_otp_rejection_evidence(page)
            inspection = await self._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=runtime.qr_scanned_seen,
                capture_screenshot=False,
                email_otp_action=True,
            )
            await _log_auth_inspection(
                runtime,
                "email_otp_post_click_inspection",
                inspection,
            )
            if inspection.detection.status == "connected" and inspection.page is not page:
                await self._set_runtime_page(runtime, inspection.page)
            await self._apply_page_detection(
                runtime,
                detection=inspection.detection,
                screenshot_png=inspection.screenshot_png,
                qr_expired=inspection.qr_expired,
                pages_count=inspection.pages_count,
            )
            if rejection_code is not None:
                return rejection_code, rejection_category
            if inspection.detection.status == "connected":
                return "email_otp_submitted_confirmed", "authenticated_warm_evidence"
            if not inspection.detection.email_challenge_detected:
                return (
                    "email_otp_submitted_confirmed",
                    "post_submit_security_challenge"
                    if inspection.detection.security_challenge_detected
                    else "email_challenge_disappeared",
                )

        return "email_otp_submit_not_confirmed", "email_challenge_unchanged"

    async def _reconcile_email_otp_post_submit(
        self,
        runtime: _AuthBrowserRuntime,
        submitted_page: Any,
        session: User1688AuthSessionView,
        *,
        confirmation_strategy: str,
        submitted_surface_type: Literal["page", "frame"],
        submitted_frame_id: int | None,
    ) -> AuthBrowserStatusView:
        elapsed_seconds = 0.0
        previous_page = submitted_page
        previous_url_category = _post_otp_url_category(getattr(submitted_page, "url", ""))
        previous_frame_ids = _live_frame_ids(submitted_page)
        saw_warm_hint = False
        safe_strategy = _safe_confirmation_strategy(confirmation_strategy)
        pages_count = frames_count = 0
        url_category = title_category = "unavailable"
        navigation = False
        challenge_diagnostics: dict[str, Any] = {}

        def log_state(
            reason_code: str,
            *,
            challenge_category: str = "none",
            warm_evidence_category: str = "none",
        ) -> None:
            _log_email_otp_post_submit(
                runtime,
                elapsed_seconds=elapsed_seconds,
                pages_count=pages_count,
                frames_count=frames_count,
                url_category=url_category,
                title_category=title_category,
                navigation_or_page_replacement=navigation,
                recognized_challenge_category=challenge_category,
                warm_evidence_category=warm_evidence_category,
                confirmation_strategy=safe_strategy,
                final_reason_code=reason_code,
                challenge_diagnostics=challenge_diagnostics,
            )

        await self._set_runtime(
            runtime,
            status="waiting",
            error=None,
            login_detection_reason="email_otp_post_submit_waiting",
            post_otp_reason_code="email_otp_post_submit_waiting",
        )
        log_state("email_otp_post_submit_waiting")

        for delay_seconds in _EMAIL_OTP_POST_SUBMIT_DELAYS_SECONDS:
            if delay_seconds > 0:
                await self._sleep(delay_seconds)
                elapsed_seconds += delay_seconds

            primary_page, stale_reason = await self._revalidate_email_otp_post_submit_runtime(
                runtime,
                submitted_page,
                session,
            )
            if primary_page is None:
                reason_code = stale_reason or "email_otp_post_submit_runtime_mismatch"
                await self._set_runtime(
                    runtime,
                    status="stale_runtime",
                    error=reason_code,
                    login_detection_reason=reason_code,
                    post_otp_reason_code=reason_code,
                    cold_verification_requested=False,
                )
                log_state(reason_code, challenge_category="stale_runtime")
                return _runtime_view(runtime, now=self._clock())

            inspection = await _inspect_auth_context_pages_once(
                primary_page,
                auth_flow_started=True,
                qr_scanned_seen=runtime.qr_scanned_seen,
                capture_screenshot=False,
            )
            current_frame_ids = _live_frame_ids(primary_page)
            frame_replaced = (
                (
                    submitted_surface_type == "frame"
                    and submitted_frame_id not in current_frame_ids
                )
                or bool(previous_frame_ids and current_frame_ids != previous_frame_ids)
            )
            pages_count = inspection.pages_count
            url_category = _post_otp_url_category(inspection.detection.current_url)
            page_replaced = inspection.page is not previous_page
            navigation = page_replaced or url_category != previous_url_category
            if inspection.page is not runtime.page and _auth_page_is_live(inspection.page):
                await self._set_runtime_page(runtime, inspection.page)

            (
                challenge_category,
                challenge_reason,
                challenge_diagnostics,
            ) = await _classify_email_otp_post_submit_state(
                primary_page,
                inspection,
            )
            authenticated_candidate = await self._apply_page_detection(
                runtime,
                detection=inspection.detection,
                screenshot_png=inspection.screenshot_png,
                qr_expired=inspection.qr_expired,
                pages_count=inspection.pages_count,
                post_otp_reason_override=challenge_reason,
            )
            title_category = _post_otp_title_category(inspection.detection.page_title)
            frames_count = sum(
                1 for surface in inspection.surface_classifications if surface.surface_type == "frame"
            )

            if frame_replaced:
                log_state(
                    "email_otp_post_submit_frame_replaced",
                    challenge_category=challenge_category,
                )
            elif navigation:
                log_state(
                    "email_otp_post_submit_navigation",
                    challenge_category=challenge_category,
                )

            if authenticated_candidate:
                await self._set_runtime(
                    runtime,
                    error=None,
                    post_otp_reason_code="email_otp_post_submit_warm_authenticated",
                )
                log_state(
                    "email_otp_post_submit_warm_authenticated",
                    warm_evidence_category=_post_otp_warm_evidence_category(
                        inspection.detection.reason
                    ),
                )
                return await self.get_runtime_state(session)

            if challenge_reason is not None:
                retained = await self._retain_email_otp_post_submit_reason(
                    runtime,
                    challenge_reason,
                    status=_post_otp_status_for_reason(challenge_reason),
                )
                final_reason = (
                    challenge_reason
                    if retained
                    else "email_otp_post_submit_session_not_current"
                )
                log_state(final_reason, challenge_category=challenge_category)
                return await self.get_runtime_state(session)

            if inspection.detection.reason in {
                "auth_success_hint_only",
                "authenticated_cookie_hint_only",
                "authenticated_navigation_hint_only",
            }:
                saw_warm_hint = True
            log_state(
                "email_otp_post_submit_unknown_state",
                challenge_category="unknown_state",
                warm_evidence_category="unconfirmed_hint" if saw_warm_hint else "none",
            )
            previous_page = inspection.page
            previous_url_category = url_category
            previous_frame_ids = current_frame_ids

        final_reason = (
            "email_otp_post_submit_warm_evidence_not_confirmed"
            if saw_warm_hint
            else "email_otp_post_submit_timeout"
        )
        retained = await self._retain_email_otp_post_submit_reason(
            runtime,
            final_reason,
            status="waiting",
        )
        if not retained:
            final_reason = "email_otp_post_submit_session_not_current"
        log_state(
            final_reason,
            challenge_category="unknown_state",
            warm_evidence_category="unconfirmed_hint" if saw_warm_hint else "none",
        )
        return await self.get_runtime_state(session)

    async def _revalidate_email_otp_post_submit_runtime(
        self,
        runtime: _AuthBrowserRuntime,
        submitted_page: Any,
        session: User1688AuthSessionView,
    ) -> tuple[Any | None, str | None]:
        try:
            expected_profile = _validated_profile_dir(session)
        except ValueError:
            return None, "email_otp_post_submit_runtime_mismatch"

        async with self._lock:
            runtime_matches = (
                self._runtimes.get(session.id) is runtime
                and not runtime.stopping
                and _runtime_is_active(runtime)
                and runtime.auth_session_id == session.id
                and runtime.telegram_user_id == session.telegram_user_id
                and runtime.profile_dir == expected_profile
            )
            runtime_page = runtime.page
        if not runtime_matches:
            return None, "email_otp_post_submit_runtime_mismatch"

        now = _as_utc(self._clock()) or _utc_now()
        if now >= runtime.expires_at:
            await self._guarded_transition(
                runtime,
                mark_auth_session_expired,
                now,
                runtime_owned=True,
                allow_elapsed=True,
                expired_at=now,
            )
            return None, "email_otp_post_submit_session_not_current"
        if await self._guarded_transition(
            runtime,
            None,
            now,
            runtime_owned=True,
        ) is None:
            return None, "email_otp_post_submit_session_not_current"

        seed_page = runtime_page if runtime_page is not None else submitted_page
        live_pages = tuple(
            page for page in _live_auth_context_pages(seed_page) if _auth_page_is_live(page)
        )
        if not live_pages:
            return None, "email_otp_post_submit_runtime_mismatch"
        if runtime_page is not None and _auth_page_is_live(runtime_page):
            return runtime_page, None
        replacement = live_pages[0]
        await self._set_runtime_page(runtime, replacement)
        return replacement, None

    async def _retain_email_otp_post_submit_reason(
        self,
        runtime: _AuthBrowserRuntime,
        reason_code: str,
        *,
        status: AuthBrowserPublicStatus,
    ) -> bool:
        safe_reason = _safe_post_otp_reason_code(reason_code)
        if safe_reason is None:
            safe_reason = "email_otp_post_submit_unknown_state"
        now = _as_utc(self._clock()) or _utc_now()
        transition = await self._guarded_transition(
            runtime,
            mark_auth_session_waiting_for_login,
            now,
            runtime_owned=True,
            used_at=now,
            last_error=safe_reason,
        )
        if transition is None or not transition.applied:
            await self._set_runtime(
                runtime,
                status="stale_runtime",
                error="email_otp_post_submit_session_not_current",
                login_detection_reason="email_otp_post_submit_session_not_current",
                post_otp_reason_code="email_otp_post_submit_session_not_current",
                cold_verification_requested=False,
            )
            return False
        await self._set_runtime(
            runtime,
            status=status,
            error=safe_reason,
            login_detection_reason=safe_reason,
            post_otp_reason_code=safe_reason,
            cold_verification_requested=False,
        )
        return True

    async def _verify_post_confirm_login(
        self,
        runtime: _AuthBrowserRuntime,
        primary_page: Any,
        *,
        allow_workspace_navigation: bool = False,
    ) -> None:
        attempted_at = self._clock()
        await self._set_runtime(
            runtime,
            phone_confirm_attempted_at=attempted_at,
            login_detection_reason="post_confirm_check_pending",
        )
        probe_page = primary_page
        navigated = False
        for attempt in range(_POST_CONFIRM_CHECK_ATTEMPTS):
            inspection = await self._inspect_runtime_context(
                runtime,
                probe_page,
                auth_flow_started=True,
                qr_scanned_seen=True,
                capture_screenshot=not runtime.suppress_challenge_screenshots,
            )
            await _log_auth_inspection(
                runtime,
                "post_confirm_probe",
                inspection,
                attempt=attempt + 1,
            )
            if inspection.detection.status == "connected" and inspection.page is not probe_page:
                await self._set_runtime_page(runtime, inspection.page)
            authenticated_candidate = await self._apply_page_detection(
                runtime,
                detection=inspection.detection,
                screenshot_png=inspection.screenshot_png,
                qr_expired=inspection.qr_expired,
                pages_count=inspection.pages_count,
            )
            if authenticated_candidate:
                return
            if inspection.detection.status in _SECURITY_CHALLENGE_STATUSES:
                return

            if not navigated and (
                _is_login_page(inspection.page) or allow_workspace_navigation
            ):
                try:
                    await _navigate_to_login(inspection.page, _auth_verify_url())
                    probe_page = inspection.page
                    navigated = True
                except Exception:
                    logger.warning(
                        "user_1688_auth_post_confirm_navigation_failed auth_session_id=%s",
                        runtime.auth_session_id,
                        exc_info=True,
                    )
            if attempt + 1 < _POST_CONFIRM_CHECK_ATTEMPTS:
                await self._sleep(_POST_CONFIRM_CHECK_DELAY_SECONDS)

        final_reason = (
            "qr_expired_after_scan_post_confirm_check_needed"
            if runtime.qr_expired
            else "qr_scanned_waiting_phone_confirmation"
            if runtime.phone_confirmation_pending
            else "phone_confirm_not_detected"
        )
        await self._set_runtime(
            runtime,
            status="waiting_for_phone_confirm",
            qr_scanned=True,
            login_detection_reason=final_reason,
        )
        _log_auth_event(
            "cold_verification_skipped",
            runtime=runtime,
            reason=final_reason,
            warm_status="waiting_for_phone_confirm",
        )

    async def get_status(self, session: User1688AuthSessionView) -> AuthBrowserStatusView:
        return await self.get_runtime_state(session)

    async def get_screenshot(self, session: User1688AuthSessionView) -> bytes | None:
        async with self._lock:
            runtime = self._runtimes.get(session.id)
            return bytes(runtime.screenshot_png) if runtime and runtime.screenshot_png else None

    async def stop_runtime_for_session(self, session: User1688AuthSessionView) -> None:
        profile_dir = _validated_profile_dir(session)
        lifecycle_lock = await self._profile_lifecycle_lock(profile_dir)
        async with lifecycle_lock:
            await self._stop_profile_runtimes(profile_dir, only_session_id=session.id)

    async def cleanup_profile_runtime(self, profile_dir: str | Path) -> Any:
        normalized = Path(profile_dir).expanduser().resolve(strict=False)
        telegram_user_id = _telegram_user_id_for_profile_dir(normalized)
        cleanup = await _cleanup_profile(telegram_user_id)
        if bool(getattr(cleanup, "final_busy", False)):
            details = "; ".join(str(item) for item in (getattr(cleanup, "errors", ()) or ()))
            suffix = f": {details}" if details else ""
            raise AuthBrowserQrRefreshError(
                "browser_profile_cleanup_failed",
                last_error=f"browser_profile_cleanup_failed{suffix}",
                recoverable=True,
            )
        return cleanup

    async def restart_runtime_for_session(
        self,
        session: User1688AuthSessionView,
    ) -> AuthBrowserStatusView:
        profile_dir = _validated_profile_dir(session)
        status = str(session.status or "").strip()
        if session.is_expired or status in {
            User1688AuthSessionStatus.EXPIRED.value,
            User1688AuthSessionStatus.REVOKED.value,
            User1688AuthSessionStatus.CONNECTED.value,
        }:
            raise AuthBrowserQrRefreshError(
                "auth_session_not_restartable",
                status=_status_from_db_session(session),
                last_error=session.last_error,
            )

        active_page = None
        async with self._lock:
            active_runtime = self._runtimes.get(session.id)
            if (
                active_runtime is not None
                and _runtime_is_active(active_runtime)
                and active_runtime.status in _SECURITY_CHALLENGE_STATUSES
            ):
                raise AuthBrowserQrRefreshError(
                    "security_verification_in_progress",
                    status=active_runtime.status,
                    last_error="security_verification_in_progress",
                )
            if active_runtime is not None and _runtime_is_active(active_runtime):
                active_page = active_runtime.page

        if active_runtime is not None and active_page is not None:
            async with active_runtime.page_lock:
                async with self._lock:
                    runtime_matches = (
                        self._runtimes.get(session.id) is active_runtime
                        and active_runtime.page is active_page
                        and _runtime_is_active(active_runtime)
                    )
                if runtime_matches:
                    inspection = await self._inspect_runtime_context(
                        active_runtime,
                        active_page,
                        auth_flow_started=True,
                        qr_scanned_seen=active_runtime.qr_scanned_seen,
                        capture_screenshot=not active_runtime.suppress_challenge_screenshots,
                    )
                    await _log_auth_inspection(
                        active_runtime,
                        "restart_preflight_inspection",
                        inspection,
                    )
                    if inspection.detection.status in _SECURITY_CHALLENGE_STATUSES:
                        await self._apply_page_detection(
                            active_runtime,
                            detection=inspection.detection,
                            screenshot_png=inspection.screenshot_png,
                            qr_expired=inspection.qr_expired,
                            pages_count=inspection.pages_count,
                        )
                        raise AuthBrowserQrRefreshError(
                            "security_verification_in_progress",
                            status=inspection.detection.status,
                            last_error="security_verification_in_progress",
                        )

        lifecycle_lock = await self._profile_lifecycle_lock(profile_dir)
        async with lifecycle_lock:
            now = self._clock(); refreshed = await self._guarded_transition(session, mark_auth_session_waiting_for_login, now, used_at=now)
            if refreshed is None or not refreshed.applied or refreshed.session is None: raise AuthBrowserQrRefreshError("auth_session_not_restartable", last_error="auth_session_no_longer_active")
            await self._stop_profile_runtimes(profile_dir)
            await self.cleanup_profile_runtime(profile_dir)
            try:
                refreshed_session = refreshed
            except ValueError as exc:
                raise AuthBrowserQrRefreshError(
                    "auth_session_not_restartable",
                    last_error=str(exc),
                ) from exc
            async with self._lock:
                return self._spawn_runtime_locked(refreshed_session.session, profile_dir)

    async def refresh_qr_for_session(
        self,
        session: User1688AuthSessionView,
    ) -> AuthBrowserStatusView:
        db_status = str(session.status or "").strip()
        if db_status == User1688AuthSessionStatus.FAILED.value:
            raise AuthBrowserQrRefreshError(
                "auth_browser_failed",
                status="failed",
                last_error=session.last_error or "auth_browser_failed",
                recoverable=True,
            )
        if db_status == User1688AuthSessionStatus.CONNECTED.value:
            raise AuthBrowserQrRefreshError("auth_session_connected", status="connected")

        async with self._lock:
            self._prune_finished_locked()
            runtime = self._runtimes.get(session.id)
            runtime_active = bool(runtime and _runtime_is_active(runtime))

        if not runtime_active:
            process_ids = await _profile_process_ids(session.telegram_user_id)
            if process_ids:
                raise AuthBrowserQrRefreshError(
                    "auth_runtime_missing_profile_busy",
                    status="stale_runtime",
                    last_error="auth_runtime_missing_profile_busy",
                    recoverable=True,
                )
            return await self.restart_runtime_for_session(session)

        assert runtime is not None
        if runtime.connect_engine == "raw_chrome":
            raise AuthBrowserQrRefreshError(
                "manual_interaction_required",
                status=runtime.status,
                last_error="manual_interaction_required",
            )
        async with self._lock:
            if runtime.status in {"connected", "failed"}:
                raise AuthBrowserQrRefreshError(
                    "auth_browser_failed" if runtime.status == "failed" else "auth_session_connected",
                    status=runtime.status,
                    last_error=runtime.error,
                    recoverable=runtime.status == "failed",
                )
            if runtime.status in _SECURITY_CHALLENGE_STATUSES:
                raise AuthBrowserQrRefreshError(
                    "security_verification_in_progress",
                    status=runtime.status,
                    last_error="security_verification_in_progress",
                )
            page = runtime.page
            if page is None:
                return _runtime_view(runtime)

        async with runtime.page_lock:
            async with self._lock:
                if self._runtimes.get(session.id) is not runtime or runtime.page is not page:
                    raise AuthBrowserQrRefreshError("auth_browser_runtime_not_active")
            try:
                preflight = await self._inspect_runtime_context(
                    runtime,
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=runtime.qr_scanned_seen,
                    capture_screenshot=not runtime.suppress_challenge_screenshots,
                )
                await _log_auth_inspection(runtime, "qr_refresh_preflight_inspection", preflight)
                if preflight.detection.status in _SECURITY_CHALLENGE_STATUSES:
                    await self._apply_page_detection(
                        runtime,
                        detection=preflight.detection,
                        screenshot_png=preflight.screenshot_png,
                        qr_expired=preflight.qr_expired,
                        pages_count=preflight.pages_count,
                    )
                    raise AuthBrowserQrRefreshError(
                        "security_verification_in_progress",
                        status=preflight.detection.status,
                        last_error="security_verification_in_progress",
                    )
                clicked = await _click_qr_refresh(page)
                fallback_reason = None
                if not clicked:
                    fallback_reason = await _reload_or_navigate_login(page)
                await self._sleep(1.5)
                inspection = await self._inspect_runtime_context(
                    runtime,
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=runtime.qr_scanned_seen,
                    capture_screenshot=not runtime.suppress_challenge_screenshots,
                )
            except AuthBrowserQrRefreshError:
                raise
            except Exception as exc:
                logger.warning(
                    "user_1688_auth_qr_refresh_failed auth_session_id=%s error=%s",
                    runtime.auth_session_id,
                    exc.__class__.__name__,
                )
                raise AuthBrowserQrRefreshError("qr_refresh_failed") from exc

            await self._apply_page_detection(
                runtime,
                screenshot_png=inspection.screenshot_png,
                qr_expired=inspection.qr_expired,
                detection=inspection.detection,
                pages_count=inspection.pages_count,
            )
            if fallback_reason and runtime.status != "connected":
                await self._set_runtime(runtime, login_detection_reason=fallback_reason)
            return _runtime_view(runtime)

    async def refresh_qr(self, session: User1688AuthSessionView) -> AuthBrowserStatusView:
        return await self.refresh_qr_for_session(session)

    async def start_fresh_qr_login_for_session(
        self,
        session: User1688AuthSessionView,
    ) -> AuthBrowserStatusView:
        db_status = str(session.status or "").strip()
        if (
            bool(getattr(session, "is_expired", False))
            or db_status
            in {
                User1688AuthSessionStatus.EXPIRED.value,
                User1688AuthSessionStatus.REVOKED.value,
            }
        ):
            raise AuthBrowserQrRefreshError("auth_session_not_restartable")
        if db_status == User1688AuthSessionStatus.CONNECTED.value:
            raise AuthBrowserQrRefreshError("auth_session_connected", status="connected")
        if db_status == User1688AuthSessionStatus.FAILED.value:
            raise AuthBrowserQrRefreshError(
                "auth_browser_failed",
                status="failed",
                last_error=session.last_error or "auth_browser_failed",
                recoverable=True,
            )

        try:
            expected_profile = _validated_profile_dir(session)
        except (AttributeError, TypeError, ValueError) as exc:
            raise AuthBrowserQrRefreshError(
                "auth_session_profile_mismatch"
            ) from exc

        async with self._lock:
            self._prune_finished_locked()
            runtime = self._runtimes.get(session.id)
            if runtime is None or not _runtime_is_active(runtime):
                raise AuthBrowserQrRefreshError("fresh_qr_runtime_not_active")
            if runtime.connect_engine == "raw_chrome":
                raise AuthBrowserQrRefreshError(
                    "manual_interaction_required",
                    status=runtime.status,
                    last_error="manual_interaction_required",
                )
            if (
                runtime.telegram_user_id != session.telegram_user_id
                or runtime.profile_dir != expected_profile
                or runtime.stopping
            ):
                raise AuthBrowserQrRefreshError("auth_session_profile_mismatch")
            if runtime.status in {"connected", "failed"}:
                raise AuthBrowserQrRefreshError(
                    "auth_browser_failed"
                    if runtime.status == "failed"
                    else "auth_session_connected",
                    status=runtime.status,
                    last_error=runtime.error,
                    recoverable=runtime.status == "failed",
                )
            if runtime.cold_verification_requested:
                raise AuthBrowserQrRefreshError("fresh_qr_runtime_changed")
            if runtime.status in _SECURITY_CHALLENGE_STATUSES:
                raise AuthBrowserQrRefreshError(
                    "security_verification_in_progress",
                    status=runtime.status,
                    last_error="security_verification_in_progress",
                )
            page = runtime.page
            if page is None or not _auth_page_is_live(page):
                raise AuthBrowserQrRefreshError("fresh_qr_runtime_not_active")

        if not await self._manual_check_runtime_is_current(session, runtime):
            raise AuthBrowserQrRefreshError("auth_session_not_current")

        operation_reserved = False
        try:
            async with self._lock:
                if (
                    self._runtimes.get(session.id) is not runtime
                    or runtime.page is not page
                    or runtime.profile_dir != expected_profile
                    or runtime.stopping
                    or runtime.cold_verification_requested
                    or not _runtime_is_active(runtime)
                ):
                    raise AuthBrowserQrRefreshError("fresh_qr_runtime_changed")
                if runtime.fresh_qr_navigation_in_progress:
                    raise AuthBrowserQrRefreshError(
                        "fresh_qr_navigation_in_progress",
                        status=runtime.status,
                        recoverable=True,
                    )
                now = _as_utc(self._clock()) or _utc_now()
                last_requested_at = _as_utc(runtime.fresh_qr_last_requested_at)
                if (
                    last_requested_at is not None
                    and (now - last_requested_at).total_seconds()
                    < _FRESH_QR_REQUEST_COOLDOWN_SECONDS
                ):
                    raise AuthBrowserQrRefreshError(
                        "fresh_qr_rate_limited",
                        status=runtime.status,
                        recoverable=True,
                    )
                runtime.fresh_qr_navigation_in_progress = True
                runtime.fresh_qr_last_requested_at = now
                operation_reserved = True

            async with runtime.page_lock:
                if not await self._manual_check_runtime_is_current(session, runtime):
                    raise AuthBrowserQrRefreshError("auth_session_not_current")
                async with self._lock:
                    if (
                        self._runtimes.get(session.id) is not runtime
                        or runtime.page is not page
                        or runtime.profile_dir != expected_profile
                        or runtime.stopping
                        or runtime.cold_verification_requested
                        or not _runtime_is_active(runtime)
                        or not _auth_page_is_live(page)
                    ):
                        raise AuthBrowserQrRefreshError("fresh_qr_runtime_changed")

                preflight = await _inspect_auth_context_pages_once(
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=runtime.qr_scanned_seen,
                    capture_screenshot=False,
                )
                if preflight.detection.status in _SECURITY_CHALLENGE_STATUSES:
                    await self._apply_page_detection(
                        runtime,
                        detection=preflight.detection,
                        screenshot_png=None,
                        qr_expired=preflight.qr_expired,
                        pages_count=preflight.pages_count,
                    )
                    raise AuthBrowserQrRefreshError(
                        "security_verification_in_progress",
                        status=preflight.detection.status,
                        last_error="security_verification_in_progress",
                    )

                _log_auth_event(
                    "fresh_qr_login_requested",
                    runtime=runtime,
                    selected_page_host_category=(
                        preflight.detection.url_host_category
                    ),
                    selected_page_path_category=(
                        preflight.detection.url_path_category
                    ),
                    runtime_reused=True,
                    new_runtime_created=False,
                )
                try:
                    fresh_qr_login_url = _approved_fresh_qr_login_url()
                except ValueError as exc:
                    raise AuthBrowserQrRefreshError(
                        "fresh_qr_login_entry_not_approved"
                    ) from exc
                await _navigate_to_fresh_qr_login(page, fresh_qr_login_url)
                if not await self._manual_check_runtime_is_current(session, runtime):
                    raise AuthBrowserQrRefreshError("auth_session_not_current")
                async with self._lock:
                    if (
                        self._runtimes.get(session.id) is not runtime
                        or runtime.page is not page
                        or runtime.profile_dir != expected_profile
                        or runtime.stopping
                        or runtime.cold_verification_requested
                        or not _runtime_is_active(runtime)
                        or not _auth_page_is_live(page)
                    ):
                        raise AuthBrowserQrRefreshError("fresh_qr_runtime_changed")
                await _show_qr_login(page)
                if not await self._manual_check_runtime_is_current(session, runtime):
                    raise AuthBrowserQrRefreshError("auth_session_not_current")
                await self._set_runtime(
                    runtime,
                    qr_expired=False,
                    qr_scanned=False,
                    qr_scanned_seen=False,
                    qr_scanned_at=None,
                    phone_confirmation_pending=False,
                    phone_confirm_attempted_at=None,
                    qr_state_text=None,
                    security_challenge_detected=False,
                    email_challenge_detected=False,
                    masked_email=None,
                )
                await self._sleep(1.5)
                inspection = await self._inspect_runtime_context(
                    runtime,
                    page,
                    auth_flow_started=True,
                    qr_scanned_seen=False,
                    capture_screenshot=not runtime.suppress_challenge_screenshots,
                )
                if not await self._manual_check_runtime_is_current(session, runtime):
                    raise AuthBrowserQrRefreshError("auth_session_not_current")
                await _log_auth_inspection(
                    runtime,
                    "fresh_qr_login_inspection",
                    inspection,
                    runtime_reused=True,
                    new_runtime_created=False,
                )
                await self._apply_page_detection(
                    runtime,
                    detection=inspection.detection,
                    screenshot_png=inspection.screenshot_png,
                    qr_expired=inspection.qr_expired,
                    pages_count=inspection.pages_count,
                )
                return _runtime_view(runtime)
        finally:
            if operation_reserved:
                async with self._lock:
                    runtime.fresh_qr_navigation_in_progress = False

    async def wait_until_complete(self, auth_session_id: int) -> None:
        async with self._lock:
            runtime = self._runtimes.get(int(auth_session_id))
            task = runtime.task if runtime else None
        if task is not None:
            await task

    async def shutdown(self) -> None:
        async with self._lock:
            runtimes = list(self._runtimes.values())
        await self._stop_runtime_objects(runtimes)

    async def _profile_lifecycle_lock(self, profile_dir: Path) -> asyncio.Lock:
        key = str(profile_dir)
        async with self._lock:
            return self._profile_locks.setdefault(key, asyncio.Lock())

    async def _guarded_transition(self, subject: Any, transition: Any, now: datetime, *, runtime_owned: bool = False, allow_elapsed: bool = False, **kwargs: Any) -> Any:
        auth_session_id = getattr(subject, "auth_session_id", getattr(subject, "id", None))
        async with self._lock:
            if runtime_owned and (self._runtimes.get(auth_session_id) is not subject or subject.stopping): return None
            async with user_1688_session_service.AsyncSessionLocal() as session:
                if session.info.update({"user_1688_auth_transition_now": now, "user_1688_auth_transition_allow_elapsed": allow_elapsed}) is not None or not await _auth_session_is_current(auth_session_id, subject.telegram_user_id, subject.profile_dir, session=session, now=now, allow_elapsed=allow_elapsed): return None
                if transition is None: return subject
                result = await transition(auth_session_id, session=session, **kwargs); await session.commit(); return result
    def _spawn_runtime_locked(
        self,
        session: User1688AuthSessionView,
        profile_dir: Path,
    ) -> AuthBrowserStatusView:
        status = _status_from_db_session(session)
        connect_engine = _connect_engine_for_user(session.telegram_user_id)
        runtime = _AuthBrowserRuntime(
            auth_session_id=session.id,
            telegram_user_id=session.telegram_user_id,
            profile_dir=profile_dir,
            expires_at=_as_utc(session.expires_at) or self._clock(),
            auth_public_id=_mask_auth_public_id(getattr(session, "public_id", None)),
            status=status,
            error=session.last_error,
            post_otp_reason_code=_safe_post_otp_reason_code(session.last_error),
            connect_engine=connect_engine,
            interactive_display=(
                configured_interactive_1688_display()
                if connect_engine == "raw_chrome"
                else None
            ),
        )
        self._runtimes[session.id] = runtime
        if status not in {"connected", "failed"}:
            runtime.status = "browser_starting"
            runtime.task = asyncio.create_task(
                self._run(runtime),
                name=f"user-1688-auth-browser-{session.id}",
            )
        return _runtime_view(runtime)

    async def _stop_profile_runtimes(
        self,
        profile_dir: Path,
        *,
        only_session_id: int | None = None,
        exclude_session_id: int | None = None,
    ) -> None:
        async with self._lock:
            runtimes = [
                runtime
                for runtime in self._runtimes.values()
                if runtime.profile_dir == profile_dir
                and (only_session_id is None or runtime.auth_session_id == int(only_session_id))
                and (exclude_session_id is None or runtime.auth_session_id != int(exclude_session_id))
            ]
        await self._stop_runtime_objects(runtimes)

    async def _stop_runtime_objects(self, runtimes: list[_AuthBrowserRuntime]) -> None:
        tasks: list[asyncio.Task[None]] = []
        async with self._lock:
            for runtime in runtimes:
                runtime.stopping = True
                task = runtime.task
                if task is not None and not task.done():
                    task.cancel()
                    tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self._lock:
            for runtime in runtimes:
                if self._runtimes.get(runtime.auth_session_id) is runtime:
                    self._runtimes.pop(runtime.auth_session_id, None)

    async def _run(self, runtime: _AuthBrowserRuntime) -> None:
        if runtime.connect_engine == "raw_chrome":
            await self._run_commercial_raw_chrome(runtime)
            return
        await self._run_playwright(runtime)

    async def _run_commercial_raw_chrome(self, runtime: _AuthBrowserRuntime) -> None:
        owner = self._interactive_connect_owner or InteractiveChromeConnectOwner(
            sleep=self._sleep,
            clock=self._clock,
        )

        async def should_continue() -> bool:
            current = await self._guarded_transition(
                runtime,
                None,
                self._clock(),
                runtime_owned=True,
                allow_elapsed=True,
            )
            return (
                current is not None
                and not runtime.terminal_connected_owner_cleanup_requested.is_set()
            )

        async def controller_retry_requested() -> bool:
            if not runtime.controller_retry_requested.is_set():
                return False
            runtime.controller_retry_requested.clear()
            return True

        async def set_controlled_page(page: Any | None) -> None:
            await self._set_runtime_page(runtime, page)

        async def observe(observation: InteractiveConnectObservation) -> None:
            verification = observation.verification
            if verification.production_connected:
                status: AuthBrowserPublicStatus = "workspace_verification_pending"
                reason = "manual_chrome_authenticated_fresh_verification_pending"
            elif verification.reason == "qr_login":
                status = "waiting_for_scan"
                reason = "manual_chrome_qr_login"
            elif verification.reason == "login_required":
                status = "waiting"
                reason = "manual_chrome_login_required"
            elif verification.evidence_category == "security_challenge":
                status = "security_verification_required"
                reason = "manual_chrome_security_verification_required"
            else:
                status = "waiting"
                reason = "manual_chrome_authentication_unproven"
            await self._set_runtime(
                runtime,
                status=status,
                screenshot_png=observation.screenshot_png,
                error=None,
                login_detection_reason=reason,
                security_challenge_detected=(status == "security_verification_required"),
                cold_verification_requested=verification.production_connected,
                preserve_terminal_connected=True,
            )

        async def set_interactive_access(available: bool) -> None:
            if available:
                if runtime.interactive_display != PROTECTED_1688_NOVNC_DISPLAY:
                    raise RuntimeError("interactive_access_display_mismatch")
                if not await interactive_connect_access_registry.authorize(
                    runtime.auth_session_id
                ):
                    raise RuntimeError("interactive_access_previous_viewer_not_drained")
            else:
                # Revoke the status authority first so no new viewer can pass
                # the API authorization check while existing viewers drain.
                # A quarantined owner outlives broker runtime pruning, so do
                # not mutate or republish the captured runtime after prune.
                async with self._lock:
                    if self._runtimes.get(runtime.auth_session_id) is runtime:
                        runtime.interactive_access_authorized = False
                drained = await interactive_connect_access_registry.revoke_and_wait(
                    runtime.auth_session_id,
                    wait_seconds=3.0,
                )
                remaining_viewers = await interactive_connect_access_registry.connection_count(
                    runtime.auth_session_id
                )
                if not drained or remaining_viewers != 0:
                    raise RuntimeError("interactive_access_viewer_drain_timeout")
                return
            await self._set_runtime(
                runtime,
                interactive_access_authorized=True,
                status="login_required",
                error=None,
                login_detection_reason="manual_human_browser_ready",
            )

        def log_chrome_observability(event: str, fields: dict[str, Any]) -> None:
            _log_auth_event(
                event,
                runtime=runtime,
                **fields,
            )

        def log_handoff_result(
            outcome: InteractiveConnectOutcome,
            *,
            final_public_status: str,
            apply_result: Any | None,
        ) -> None:
            try:
                _log_auth_event(
                    "manual_to_fresh_auth_handoff_result",
                    runtime=runtime,
                    warm_authenticated=outcome.warm_authenticated,
                    manual_cleanup_succeeded=outcome.browser_cleanup_succeeded,
                    fresh_verification_status=(
                        outcome.verification.status
                        if outcome.verification is not None
                        else "not_run"
                    ),
                    fresh_verification_reason=(
                        outcome.verification.reason
                        if outcome.verification is not None
                        else outcome.reason
                    ),
                    final_public_status=final_public_status,
                    db_demotion_applied=bool(
                        outcome.status == "reauth_required"
                        and apply_result is not None
                        and apply_result.applied
                    ),
                )
            except Exception:
                logger.info(
                    "interactive_1688_connect_observability_failed event=manual_to_fresh_auth_handoff_result error_category=logger_failure"
                )

        try:
            owner_kwargs: dict[str, Any] = {
                "telegram_user_id": runtime.telegram_user_id,
                "expires_at": runtime.expires_at,
                "login_url": _interactive_connect_landing_url(),
                "profile_process_ids": _profile_process_ids_strict,
                "observe": observe,
                "set_interactive_access": set_interactive_access,
                "should_continue": should_continue,
                "controller_retry_requested": controller_retry_requested,
                "poll_interval_seconds": self._poll_interval_seconds,
                "display": runtime.interactive_display,
            }
            if type(owner) is InteractiveChromeConnectOwner:
                owner_kwargs["observability_logger"] = log_chrome_observability
                owner_kwargs["set_controlled_page"] = set_controlled_page
            outcome: InteractiveConnectOutcome = await owner.run(**owner_kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "interactive_1688_connect_failed auth_session_id=%s telegram_user_id=%s error_category=%s",
                runtime.auth_session_id,
                runtime.telegram_user_id,
                exc.__class__.__name__,
            )
            await self._fail(runtime, "interactive_connect_failed")
            return

        if outcome.status == "timeout":
            now = self._clock()
            await self._guarded_transition(
                runtime,
                mark_auth_session_expired,
                now,
                runtime_owned=True,
                allow_elapsed=True,
                expired_at=now,
            )
            await self._set_runtime(
                runtime,
                status="failed",
                error="auth_session_expired",
                login_detection_reason="auth_session_expired",
                cold_verification_requested=False,
            )
            return
        if outcome.status == "cancelled":
            if await self._current_raw_chrome_runtime_requested_terminal_cleanup(
                runtime
            ):
                return
            if not runtime.stopping:
                await self._set_runtime(
                    runtime,
                    status="stale_runtime",
                    error="auth_session_no_longer_active",
                    login_detection_reason="auth_session_no_longer_active",
                    cold_verification_requested=False,
                )
            return

        if outcome.verification is None:
            if outcome.warm_authenticated:
                await self._set_runtime(
                    runtime,
                    status="workspace_verification_pending",
                    error=None,
                    login_detection_reason=outcome.reason,
                    cold_verification_requested=False,
                )
            else:
                await self._fail(runtime, outcome.reason)
            return

        apply_result = await self._guarded_apply_production_verification(
            runtime,
            outcome.verification,
        )
        if apply_result is None:
            await self._set_runtime(
                runtime,
                status="stale_runtime",
                error="auth_session_no_longer_active",
                login_detection_reason="auth_session_no_longer_active",
                cold_verification_requested=False,
            )
            log_handoff_result(
                outcome,
                final_public_status="stale_runtime",
                apply_result=None,
            )
            return
        if outcome.status == "verified" and apply_result.applied:
            await self._set_runtime(
                runtime,
                status="connected",
                error=None,
                login_detection_reason="fresh_production_uc_verification_succeeded",
                cold_verification_requested=False,
                security_challenge_detected=False,
            )
            log_handoff_result(
                outcome,
                final_public_status="connected",
                apply_result=apply_result,
            )
            return
        if outcome.status == "reauth_required":
            await self._set_runtime(
                runtime,
                status="login_required",
                error=None,
                login_detection_reason=outcome.reason,
                cold_verification_requested=False,
            )
            log_handoff_result(
                outcome,
                final_public_status="login_required",
                apply_result=apply_result,
            )
            return
        if (
            outcome.verification.evidence_category == "security_challenge"
            or outcome.verification.reason == "active_security_challenge"
        ):
            await self._set_runtime(
                runtime,
                status="verification_still_required",
                error=None,
                login_detection_reason="manual_security_verification_still_required",
                cold_verification_requested=False,
                security_challenge_detected=True,
            )
            log_handoff_result(
                outcome,
                final_public_status="verification_still_required",
                apply_result=apply_result,
            )
            return
        await self._set_runtime(
            runtime,
            status="workspace_verification_pending",
            error=None,
            login_detection_reason=outcome.reason,
            cold_verification_requested=False,
        )
        log_handoff_result(
            outcome,
            final_public_status="workspace_verification_pending",
            apply_result=apply_result,
        )

    async def _guarded_apply_production_verification(
        self,
        runtime: _AuthBrowserRuntime,
        verification: Any,
    ) -> Any | None:
        now = self._clock()
        async with self._lock:
            if self._runtimes.get(runtime.auth_session_id) is not runtime or runtime.stopping:
                return None
            async with user_1688_session_service.AsyncSessionLocal() as session:
                if not await _auth_session_is_current(
                    runtime.auth_session_id,
                    runtime.telegram_user_id,
                    runtime.profile_dir,
                    session=session,
                    now=now,
                ):
                    return None
                result = await apply_production_auth_verification(
                    telegram_user_id=runtime.telegram_user_id,
                    verification=verification,
                    auth_session_id=runtime.auth_session_id,
                    session=session,
                    verified_at=now,
                )
                await session.commit()
                return result

    async def _run_playwright(self, runtime: _AuthBrowserRuntime) -> None:
        profile_lease = None
        cleanup_allowed = False
        try:
            profile_lease = await acquire_1688_browser_profile_lock(
                telegram_user_id=runtime.telegram_user_id,
                wait_seconds=0,
            )
            if not profile_lease.acquired:
                await self._fail(runtime, "browser_profile_busy")
                return
            cleanup_allowed = True

            try:
                await self.cleanup_profile_runtime(runtime.profile_dir)
            except AuthBrowserQrRefreshError as exc:
                await self._fail(runtime, exc.last_error or exc.code)
                return

            primary_shutdown_result = BrowserContextShutdownResult()
            authenticated_candidate = False
            async with open_persistent_1688_context_for_profile(
                runtime.profile_dir,
                strict_close_result=primary_shutdown_result,
            ) as context:
                pages = list(getattr(context, "pages", ()) or ())
                page = pages[0] if pages else await context.new_page()
                await self._set_runtime_page(runtime, page)
                try:
                    initial_navigation = await _navigate_to_initial_login(
                        page,
                        _approved_fresh_qr_login_url(),
                    )
                    if initial_navigation.terminal_failure_reason is not None:
                        await self._fail(
                            runtime,
                            initial_navigation.terminal_failure_reason,
                        )
                        return
                    if not initial_navigation.preserve_page_state:
                        await _show_qr_login(page)

                    while True:
                        if runtime.cold_verification_requested:
                            authenticated_candidate = True
                            break
                        now = _as_utc(self._clock()) or _utc_now()
                        async with runtime.page_lock:
                            inspection = await self._inspect_runtime_context(
                                runtime,
                                page,
                                auth_flow_started=True,
                                qr_scanned_seen=runtime.qr_scanned_seen,
                                capture_screenshot=not runtime.suppress_challenge_screenshots,
                            )
                            if (
                                inspection.detection.status == "connected"
                                or inspection.detection.reason != runtime.login_detection_reason
                            ):
                                await _log_auth_inspection(
                                    runtime,
                                    "automatic_warm_inspection",
                                    inspection,
                                )
                            if inspection.detection.status == "connected" and inspection.page is not page:
                                await self._set_runtime_page(runtime, inspection.page)
                            post_otp_reason_override = (
                                await _retained_phone_binding_reason_override(
                                    runtime,
                                    page,
                                    inspection,
                                )
                            )
                            authenticated_candidate = await self._apply_page_detection(
                                runtime,
                                screenshot_png=inspection.screenshot_png,
                                qr_expired=inspection.qr_expired,
                                detection=inspection.detection,
                                pages_count=inspection.pages_count,
                                post_otp_reason_override=post_otp_reason_override,
                            )
                        if authenticated_candidate:
                            break
                        if now >= runtime.expires_at:
                            if await self._guarded_transition(runtime, mark_auth_session_expired, now, runtime_owned=True, allow_elapsed=True, expired_at=now) is None: return
                            await self._set_runtime(
                                runtime,
                                status="failed",
                                error="auth_session_expired",
                                login_detection_reason="auth_session_expired",
                            )
                            return

                        remaining = max(0.05, (runtime.expires_at - now).total_seconds())
                        await self._sleep(min(self._poll_interval_seconds, remaining))
                finally:
                    async with runtime.page_lock:
                        await self._set_runtime_page(runtime, None)
            _log_auth_shutdown(runtime, "warm_browser_shutdown", primary_shutdown_result)
            if not primary_shutdown_result.success:
                await self._fail(runtime, "auth_primary_shutdown_failed")
                return
            await self._cold_verify_and_persist(runtime)
        except asyncio.CancelledError:
            if not runtime.stopping and runtime.status not in {"connected", "failed"}:
                await self._fail(runtime, "auth_browser_cancelled")
            raise
        except AuthBrowserQrRefreshError as exc:
            if exc.code == "auth_session_not_current":
                _log_auth_event(
                    "workspace_stabilization_stopped",
                    runtime=runtime,
                    reason="auth_session_no_longer_active",
                )
                return
            await self._fail(runtime, exc.last_error or exc.code)
        except Exception as exc:
            safe_reason = _safe_auth_browser_launch_failure_reason(exc)
            if safe_reason is not None:
                logger.error(
                    "user_1688_auth_browser_launch_failed final_safe_reason=%s",
                    safe_reason,
                )
                await self._fail(runtime, safe_reason)
            else:
                logger.exception(
                    "user_1688_auth_browser_failed auth_session_id=%s telegram_user_id=%s",
                    runtime.auth_session_id,
                    runtime.telegram_user_id,
                )
                await self._fail(runtime, f"{exc.__class__.__name__}: {exc}")
        finally:
            if cleanup_allowed:
                try:
                    await self.cleanup_profile_runtime(runtime.profile_dir)
                except Exception:
                    logger.exception(
                        "user_1688_auth_browser_cleanup_failed auth_session_id=%s telegram_user_id=%s",
                        runtime.auth_session_id,
                        runtime.telegram_user_id,
                    )
            if profile_lease is not None:
                profile_lease.release()

    async def _cold_verify_and_persist(self, runtime: _AuthBrowserRuntime) -> None:
        async with self._lock:
            if runtime.cold_verification_in_progress:
                claimed = False
            else:
                runtime.cold_verification_in_progress = True
                claimed = True
        if not claimed:
            _log_auth_event(
                "duplicate_cold_verification_suppressed",
                runtime=runtime,
                trigger="cold_verification",
            )
            return
        try:
            await self._cold_verify_and_persist_claimed(runtime)
        finally:
            async with self._lock:
                runtime.cold_verification_in_progress = False
                runtime.cold_workspace_target = None

    async def _cold_verify_and_persist_claimed(
        self,
        runtime: _AuthBrowserRuntime,
    ) -> None:
        cold_workspace_target = runtime.cold_workspace_target
        if cold_workspace_target is None:
            _log_auth_event(
                "cold_workspace_navigation_suppressed",
                runtime=runtime,
                host_category="not_selected",
                path_category="not_selected",
                query_present=False,
                allowlisted_query_key_categories=(),
                status_category="validated_target_unavailable",
            )
            await self._set_runtime(
                runtime,
                status="workspace_verification_pending",
                error=None,
                phone_confirmation_pending=False,
                login_detection_reason="cold_workspace_target_rejected",
                cold_verification_requested=False,
            )
            _log_auth_event(
                "cold_verification_result",
                runtime=runtime,
                outcome="not_connected",
                cold_status="workspace_verification_pending",
                reason="cold_workspace_target_rejected",
            )
            return
        shutdown_result = BrowserContextShutdownResult()
        inspection: _AuthPageInspection | None = None
        stage = "startup"
        _log_auth_event(
            "cold_verification_started",
            runtime=runtime,
            reason="strong_warm_authentication_evidence",
        )
        try:
            async with open_persistent_1688_context_for_profile(
                runtime.profile_dir,
                strict_close_result=shutdown_result,
            ) as context:
                stage = "navigation"
                pages = list(getattr(context, "pages", ()) or ())
                page = pages[0] if pages else await context.new_page()
                entry_result = await _prepare_cold_workspace_entry(
                    runtime,
                    page,
                    cold_workspace_target,
                )
                stage = "inspection"
                if entry_result.pending_reason is not None:
                    inspection = _cold_workspace_pending_inspection(
                        page,
                        reason=entry_result.pending_reason,
                    )
                else:
                    inspection = await self._inspect_cold_workspace_with_stabilization(
                        runtime,
                        page,
                        capture_screenshot=not runtime.suppress_challenge_screenshots,
                    )
                await _log_auth_inspection(
                    runtime,
                    "cold_verification_inspection",
                    inspection,
                )
                await self._set_runtime(
                    runtime,
                    status="waiting",
                    screenshot_png=inspection.screenshot_png,
                    qr_expired=inspection.qr_expired,
                    error=None,
                    current_url=inspection.detection.current_url,
                    qr_scanned=runtime.qr_scanned_seen or inspection.detection.qr_scanned,
                    phone_confirmation_pending=inspection.detection.phone_confirmation_pending,
                    login_detection_reason=(
                        inspection.detection.reason
                        if inspection.detection.reason
                        in {
                            "cold_workspace_about_blank_detected",
                            "cold_workspace_entry_invalid",
                            "cold_workspace_navigation_failed",
                        }
                        else "cold_verification_pending"
                    ),
                    pages_count=inspection.pages_count,
                    qr_state_text=inspection.detection.qr_state_text,
                )
        except asyncio.CancelledError:
            raise
        except AuthBrowserQrRefreshError as exc:
            if exc.code != "auth_session_not_current":
                raise
            _log_auth_shutdown(runtime, "cold_browser_shutdown", shutdown_result)
            _log_auth_event(
                "cold_verification_result",
                runtime=runtime,
                outcome="stale_runtime",
                stage=stage,
            )
            return
        except Exception:
            _log_auth_shutdown(runtime, "cold_browser_shutdown", shutdown_result)
            _log_auth_event(
                "cold_verification_result",
                runtime=runtime,
                outcome="error",
                stage=stage,
            )
            logger.warning(
                "user_1688_auth_cold_verification_failed auth_session_id=%s stage=%s",
                runtime.auth_session_id,
                stage,
                exc_info=True,
            )
            await self._fail(
                runtime,
                "auth_cold_browser_start_failed"
                if stage == "startup"
                else "auth_cold_verification_failed",
            )
            return

        _log_auth_shutdown(runtime, "cold_browser_shutdown", shutdown_result)
        if not shutdown_result.success:
            await self._fail(runtime, "auth_verification_shutdown_failed")
            return
        if inspection is None:
            await self._fail(runtime, "auth_cold_verification_failed")
            return

        detection = inspection.detection
        cold_connected = detection.status == "connected" and _is_authenticated_cold_url(
            detection.current_url
        )
        if not cold_connected:
            now = _as_utc(self._clock()) or _utc_now()
            current = await self._guarded_transition(
                runtime,
                None,
                now,
                runtime_owned=True,
            )
            if current is None:
                await self._set_runtime(
                    runtime,
                    status="failed",
                    error="auth_session_no_longer_active",
                    login_detection_reason="auth_session_no_longer_active",
                    cold_verification_requested=False,
                )
                return
            if detection.status in _SECURITY_CHALLENGE_STATUSES:
                await self._set_runtime(
                    runtime,
                    status=detection.status,
                    error=None,
                    current_url=detection.current_url,
                    phone_confirmation_pending=detection.phone_confirmation_pending,
                    login_detection_reason=detection.reason,
                    pages_count=inspection.pages_count,
                    qr_state_text=detection.qr_state_text,
                    security_challenge_detected=True,
                    email_challenge_detected=detection.email_challenge_detected,
                    masked_email=detection.masked_email,
                    cold_verification_requested=False,
                )
            elif _cold_detection_is_definitive_login_required(detection):
                await self._set_runtime(
                    runtime,
                    status="login_required",
                    error=None,
                    phone_confirmation_pending=False,
                    login_detection_reason="cold_verification_login_required",
                    cold_verification_requested=False,
                )
            else:
                pending_reason = (
                    detection.reason
                    if detection.reason
                    in {
                        "cold_workspace_about_blank_detected",
                        "cold_workspace_entry_invalid",
                        "cold_workspace_navigation_failed",
                    }
                    else "cold_verification_pending"
                )
                await self._set_runtime(
                    runtime,
                    status="workspace_verification_pending",
                    error=None,
                    current_url=detection.current_url,
                    phone_confirmation_pending=False,
                    login_detection_reason=pending_reason,
                    pages_count=inspection.pages_count,
                    cold_verification_requested=False,
                )
                _log_auth_event(
                    "cold_verification_pending",
                    runtime=runtime,
                    detected_auth_state=detection.status,
                    selected_evidence_strategy=detection.reason,
                    host_category=detection.url_host_category,
                    path_category=detection.url_path_category,
                    title_category=detection.title_category,
                )
            _log_auth_event(
                "cold_verification_result",
                runtime=runtime,
                outcome="not_connected",
                cold_status=detection.status,
                reason=runtime.login_detection_reason,
            )
            return

        production_identity = resolve_browser_profile_identity(runtime.telegram_user_id)
        if production_identity.commercial:
            identity_matches = (
                runtime.profile_dir.expanduser().resolve(strict=False)
                == production_identity.user_data_dir
            )
            pending_reason = (
                "production_uc_verification_required"
                if identity_matches
                else "production_profile_identity_mismatch"
            )
            await self._set_runtime(
                runtime,
                status="workspace_verification_pending",
                error=None,
                current_url=detection.current_url,
                qr_expired=inspection.qr_expired,
                qr_scanned=runtime.qr_scanned_seen or detection.qr_scanned,
                phone_confirmation_pending=False,
                login_detection_reason=pending_reason,
                pages_count=inspection.pages_count,
                qr_state_text=detection.qr_state_text,
                cold_verification_requested=False,
                security_challenge_detected=False,
                email_challenge_detected=False,
                masked_email=None,
            )
            _log_auth_event(
                "cold_verification_result",
                runtime=runtime,
                outcome="production_verification_pending",
                cold_status=detection.status,
                reason=pending_reason,
            )
            return

        now = _as_utc(self._clock()) or _utc_now()
        connected_session = await self._guarded_transition(
            runtime,
            mark_auth_session_connected,
            now,
            runtime_owned=True,
            completed_at=now,
        )
        _log_auth_event(
            "guarded_connected_transition",
            runtime=runtime,
            applied=bool(connected_session and connected_session.applied),
        )
        if connected_session is None or not connected_session.applied:
            await self._set_runtime(
                runtime,
                status="failed",
                error="auth_session_no_longer_active",
                login_detection_reason="auth_session_no_longer_active",
                cold_verification_requested=False,
            )
            return

        runtime.status = "connected"
        runtime.error = None
        runtime.current_url = detection.current_url
        runtime.qr_expired = inspection.qr_expired
        runtime.qr_scanned = runtime.qr_scanned_seen or detection.qr_scanned
        runtime.phone_confirmation_pending = False
        runtime.login_detection_reason = "cold_verification_succeeded"
        runtime.pages_count = inspection.pages_count
        runtime.qr_state_text = detection.qr_state_text
        runtime.cold_verification_requested = False
        runtime.security_challenge_detected = False
        runtime.email_challenge_detected = False
        runtime.masked_email = None
        _log_auth_event(
            "cold_verification_result",
            runtime=runtime,
            outcome="connected",
            cold_status=detection.status,
            reason=runtime.login_detection_reason,
        )

    async def _inspect_cold_workspace_with_stabilization(
        self,
        runtime: _AuthBrowserRuntime,
        primary_page: Any,
        *,
        capture_screenshot: bool,
    ) -> _AuthPageInspection:
        elapsed_seconds = 0.0
        attempt = 1
        previous_surface_ids: tuple[int, ...] | None = None
        retained_classifications: list[_AuthSurfaceClassification] = []

        def replacement_observed() -> bool:
            nonlocal previous_surface_ids
            current_surface_ids = _live_auth_surface_ids(primary_page)
            changed = (
                previous_surface_ids is not None
                and current_surface_ids != previous_surface_ids
            )
            previous_surface_ids = current_surface_ids
            return changed

        async def require_current() -> None:
            if not await self._workspace_stabilization_runtime_is_current(
                runtime,
                allow_cold_verification=True,
            ):
                raise AuthBrowserQrRefreshError(
                    "auth_session_not_current",
                    status=runtime.status,
                )

        async def inspect_once() -> _AuthPageInspection:
            await require_current()
            result = await _inspect_auth_context_pages_once(
                primary_page,
                auth_flow_started=True,
                qr_scanned_seen=runtime.qr_scanned_seen,
                capture_screenshot=capture_screenshot,
                inspection_attempt=attempt,
                elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
                page_or_frame_replacement_observed=replacement_observed(),
            )
            await require_current()
            retained_classifications.extend(result.surface_classifications)
            return result

        inspection = await inspect_once()
        if not _cold_work_1688_workspace_shell_is_unconfirmed(inspection.detection):
            return inspection

        _log_auth_event(
            "cold_workspace_stabilization_started",
            runtime=runtime,
            host_category=inspection.detection.url_host_category,
            path_category=inspection.detection.url_path_category,
            title_category=inspection.detection.title_category,
        )
        await _log_auth_inspection(
            runtime,
            "cold_workspace_stabilization_attempt",
            inspection,
            stabilization_attempt=attempt,
            elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
        )

        for delay_seconds in _COLD_WORKSPACE_STABILIZATION_DELAYS_SECONDS:
            await require_current()
            await self._sleep(delay_seconds)
            await require_current()
            elapsed_seconds += delay_seconds
            attempt += 1
            inspection = await inspect_once()
            await _log_auth_inspection(
                runtime,
                "cold_workspace_stabilization_attempt",
                inspection,
                stabilization_attempt=attempt,
                elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
            )
            if inspection.detection.status == "connected":
                _log_auth_event(
                    "cold_workspace_stabilization_succeeded",
                    runtime=runtime,
                    stabilization_attempt=attempt,
                    elapsed_time_bucket=_workspace_elapsed_time_bucket(
                        elapsed_seconds
                    ),
                    selected_evidence_strategy=inspection.detection.reason,
                )
                break
            if (
                inspection.detection.status in _SECURITY_CHALLENGE_STATUSES
                or not _cold_work_1688_workspace_shell_is_unconfirmed(
                    inspection.detection
                )
            ):
                break

        if _cold_work_1688_workspace_shell_is_unconfirmed(inspection.detection):
            inspection = replace(
                inspection,
                detection=replace(
                    inspection.detection,
                    status="workspace_verification_pending",
                    reason="cold_verification_pending",
                ),
            )
            _log_auth_event(
                "cold_workspace_stabilization_exhausted",
                runtime=runtime,
                stabilization_attempt=attempt,
                elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
            )

        final_reason = inspection.detection.reason
        return replace(
            inspection,
            surface_classifications=tuple(
                replace(surface, selected_final_reason=final_reason)
                for surface in retained_classifications
            ),
        )

    async def _apply_page_detection(
        self,
        runtime: _AuthBrowserRuntime,
        *,
        detection: AuthPageDetection,
        screenshot_png: bytes | None,
        qr_expired: bool,
        pages_count: int,
        post_otp_reason_override: str | None = None,
    ) -> bool:
        effective = detection
        cold_workspace_target_update: _ColdWorkspaceTarget | None | object = ...
        safe_post_otp_override = _safe_post_otp_reason_code(post_otp_reason_override)
        challenge_was_active = (
            runtime.status in _SECURITY_CHALLENGE_STATUSES
            or runtime.security_challenge_detected
        )
        qr_scanned_seen = runtime.qr_scanned_seen or detection.qr_scanned
        qr_scanned_at = runtime.qr_scanned_at
        if detection.qr_scanned and qr_scanned_at is None:
            qr_scanned_at = self._clock()
        if safe_post_otp_override is not None:
            forced_status = _post_otp_status_for_reason(safe_post_otp_override)
            forced_security_challenge = forced_status in _SECURITY_CHALLENGE_STATUSES
            effective = replace(
                detection,
                status=forced_status,
                qr_scanned=runtime.qr_scanned_seen or detection.qr_scanned,
                phone_confirmation_pending=False,
                reason=safe_post_otp_override,
                security_challenge_detected=forced_security_challenge,
                email_challenge_detected=(
                    detection.email_challenge_detected
                    if forced_status == "email_verification_required"
                    else False
                ),
                challenge_evidence=(safe_post_otp_override,),
                masked_email=None,
            )
        elif detection.status == "connected":
            cold_workspace_target = detection.cold_workspace_target
            cold_workspace_target_status = (
                detection.cold_workspace_target_status_category
            )
            if (
                cold_workspace_target is None
                and not detection.url_query_present
                and not detection.url_security_token_redacted
            ):
                (
                    cold_workspace_target,
                    cold_workspace_target_status,
                ) = _validated_cold_workspace_target(detection.current_url)
            cold_workspace_target_update = cold_workspace_target
            if cold_workspace_target is not None:
                _log_auth_event(
                    "cold_workspace_target_selected",
                    runtime=runtime,
                    host_category=cold_workspace_target.host_category,
                    path_category=cold_workspace_target.path_category,
                    query_present=cold_workspace_target.query_present,
                    allowlisted_query_key_categories=(
                        cold_workspace_target.allowlisted_query_key_categories
                    ),
                    query_parameter_count=(
                        cold_workspace_target.query_parameter_count
                    ),
                    query_value_length_bucket=(
                        cold_workspace_target.query_value_length_bucket
                    ),
                    query_value_character_class_category=(
                        cold_workspace_target.query_value_character_class_category
                    ),
                    workspace_path_rule_category=(
                        cold_workspace_target.workspace_path_rule_category
                    ),
                    workspace_path_normalization_category=(
                        cold_workspace_target.workspace_path_normalization_category
                    ),
                )
            else:
                _log_auth_event(
                    "cold_workspace_target_rejected",
                    runtime=runtime,
                    host_category=detection.url_host_category,
                    path_category=detection.url_path_category,
                    query_present=detection.url_query_present,
                    allowlisted_query_key_categories=(),
                    query_parameter_count=(
                        detection.workspace_query_parameter_count
                    ),
                    query_value_length_bucket=(
                        detection.workspace_query_value_length_bucket
                    ),
                    query_value_character_class_category=(
                        detection.workspace_query_value_character_class_category
                    ),
                    status_category=cold_workspace_target_status,
                    workspace_path_rule_category=(
                        detection.workspace_path_rule_category
                    ),
                    workspace_path_normalization_category=(
                        detection.workspace_path_normalization_category
                    ),
                )
            _log_auth_event(
                "warm_authentication_evidence_accepted",
                runtime=runtime,
                host_category=detection.url_host_category,
                path_category=detection.url_path_category,
                title_category=detection.title_category,
                query_present=detection.url_query_present,
                security_token_redacted=detection.url_security_token_redacted,
                workspace_path_rule_category=(
                    detection.workspace_path_rule_category
                ),
                workspace_path_normalization_category=(
                    detection.workspace_path_normalization_category
                ),
                query_category=detection.workspace_query_category,
                query_parameter_count=detection.workspace_query_parameter_count,
                query_value_length_bucket=(
                    detection.workspace_query_value_length_bucket
                ),
                query_value_character_class_category=(
                    detection.workspace_query_value_character_class_category
                ),
                reason=detection.reason,
                selected_evidence_strategy=detection.reason,
                strong_positive_markers=(
                    detection.positive_evidence or (detection.reason,)
                ),
                negative_markers=(),
                cold_verification_requested=True,
            )
            effective = replace(
                detection,
                status="waiting",
                reason="cold_verification_pending",
            )
        elif detection.status in _SECURITY_CHALLENGE_STATUSES:
            cold_workspace_target_update = None
            _log_auth_event(
                "warm_authentication_evidence_rejected",
                runtime=runtime,
                host_category=detection.url_host_category,
                path_category=detection.url_path_category,
                title_category=detection.title_category,
                query_present=detection.url_query_present,
                security_token_redacted=detection.url_security_token_redacted,
                reason=detection.reason,
                selected_evidence_strategy=detection.reason,
                security_challenge_detected=detection.security_challenge_detected,
                email_challenge_detected=detection.email_challenge_detected,
                challenge_evidence=detection.challenge_evidence,
                cold_verification_requested=False,
            )
        elif challenge_was_active and detection.status == "waiting_for_scan":
            qr_scanned_seen = False
            qr_scanned_at = None
            effective = replace(
                detection,
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason=(
                    "security_challenge_timed_out_qr_expired"
                    if qr_expired
                    else "security_challenge_timed_out_returned_to_qr"
                ),
            )
        elif qr_scanned_seen and detection.status in {"waiting_for_scan", "login_required"}:
            effective = replace(
                detection,
                status="waiting_for_phone_confirm",
                qr_scanned=True,
                phone_confirmation_pending=False,
                reason=(
                    "qr_expired_after_scan_post_confirm_check_needed"
                    if qr_expired and runtime.phone_confirm_attempted_at is not None
                    else "qr_expired_after_scan_waiting_phone_confirmation"
                    if qr_expired
                    else "phone_confirm_not_detected"
                    if runtime.phone_confirm_attempted_at is not None
                    else "qr_scanned_waiting_phone_confirmation"
                ),
            )
        await self._set_runtime(
            runtime,
            status=effective.status,
            screenshot_png=screenshot_png,
            qr_expired=qr_expired,
            error=(
                safe_post_otp_override
                if safe_post_otp_override is not None
                else None
                if effective.status != "failed"
                else "auth_session_no_longer_active"
            ),
            current_url=effective.current_url,
            qr_scanned=qr_scanned_seen,
            qr_scanned_seen=qr_scanned_seen,
            qr_scanned_at=qr_scanned_at,
            phone_confirmation_pending=effective.phone_confirmation_pending,
            login_detection_reason=effective.reason,
            pages_count=pages_count,
            qr_state_text=effective.qr_state_text if effective.qr_state_text is not None else ...,
            security_challenge_detected=effective.security_challenge_detected,
            email_challenge_detected=effective.email_challenge_detected,
            masked_email=(
                effective.masked_email
                if effective.status == "email_verification_required"
                else None
            ),
            phone_confirm_attempted_at=(
                None
                if challenge_was_active and detection.status == "waiting_for_scan"
                else ...
            ),
            cold_verification_requested=True if detection.status == "connected" else None,
            cold_workspace_target=cold_workspace_target_update,
            suppress_challenge_screenshots=(
                True
                if effective.status == "phone_binding_required"
                else False
                if effective.status != "email_verification_required"
                else None
            ),
            post_otp_reason_code=(
                safe_post_otp_override
                if safe_post_otp_override is not None
                else "email_otp_post_submit_warm_authenticated"
                if detection.status == "connected" and runtime.post_otp_reason_code is not None
                else ...
            ),
        )
        return detection.status == "connected" and safe_post_otp_override is None

    async def _fail(self, runtime: _AuthBrowserRuntime, error: str) -> None:
        await self._guarded_transition(runtime, mark_auth_session_failed, (now := self._clock()), runtime_owned=True, error=error, failed_at=now)
        await self._set_runtime(
            runtime,
            status="failed",
            error=error,
            login_detection_reason=error,
            cold_verification_requested=False,
        )

    async def _set_runtime(
        self,
        runtime: _AuthBrowserRuntime,
        *,
        status: AuthBrowserPublicStatus | None = None,
        screenshot_png: bytes | None = None,
        qr_expired: bool | None = None,
        error: str | None | object = ...,
        current_url: str | None | object = ...,
        qr_scanned: bool | None = None,
        phone_confirmation_pending: bool | None = None,
        login_detection_reason: str | None | object = ...,
        pages_count: int | None = None,
        qr_state_text: str | None | object = ...,
        security_challenge_detected: bool | None = None,
        email_challenge_detected: bool | None = None,
        masked_email: str | None | object = ...,
        email_code_requested_at: datetime | None | object = ...,
        suppress_challenge_screenshots: bool | None = None,
        post_otp_reason_code: str | None | object = ...,
        qr_scanned_seen: bool | None = None,
        qr_scanned_at: datetime | None | object = ...,
        phone_confirm_attempted_at: datetime | None | object = ...,
        cold_verification_requested: bool | None = None,
        cold_workspace_target: _ColdWorkspaceTarget | None | object = ...,
        interactive_access_authorized: bool | None = None,
        preserve_terminal_connected: bool = False,
    ) -> None:
        async with self._lock:
            if (
                preserve_terminal_connected
                and self._runtimes.get(runtime.auth_session_id) is runtime
                and runtime.connect_engine == "raw_chrome"
                and runtime.status == "connected"
                and runtime.terminal_connected_owner_cleanup_requested.is_set()
            ):
                return
            if status is not None:
                runtime.status = status
            if screenshot_png is not None:
                runtime.screenshot_png = bytes(screenshot_png)
            if qr_expired is not None:
                runtime.qr_expired = bool(qr_expired)
            if error is not ...:
                runtime.error = error  # type: ignore[assignment]
            if current_url is not ...:
                runtime.current_url = current_url  # type: ignore[assignment]
            if qr_scanned is not None:
                runtime.qr_scanned = bool(qr_scanned)
            if phone_confirmation_pending is not None:
                runtime.phone_confirmation_pending = bool(phone_confirmation_pending)
            if login_detection_reason is not ...:
                runtime.login_detection_reason = login_detection_reason  # type: ignore[assignment]
            if pages_count is not None:
                runtime.pages_count = max(0, int(pages_count))
            if qr_state_text is not ...:
                runtime.qr_state_text = qr_state_text  # type: ignore[assignment]
            if security_challenge_detected is not None:
                runtime.security_challenge_detected = bool(security_challenge_detected)
            if email_challenge_detected is not None:
                runtime.email_challenge_detected = bool(email_challenge_detected)
            if masked_email is not ...:
                runtime.masked_email = masked_email  # type: ignore[assignment]
            if email_code_requested_at is not ...:
                runtime.email_code_requested_at = email_code_requested_at  # type: ignore[assignment]
            if suppress_challenge_screenshots is not None:
                runtime.suppress_challenge_screenshots = bool(suppress_challenge_screenshots)
            if post_otp_reason_code is not ...:
                runtime.post_otp_reason_code = _safe_post_otp_reason_code(post_otp_reason_code)
            if qr_scanned_seen is not None:
                runtime.qr_scanned_seen = bool(qr_scanned_seen)
            if qr_scanned_at is not ...:
                runtime.qr_scanned_at = qr_scanned_at  # type: ignore[assignment]
            if phone_confirm_attempted_at is not ...:
                runtime.phone_confirm_attempted_at = phone_confirm_attempted_at  # type: ignore[assignment]
            if cold_verification_requested is not None:
                runtime.cold_verification_requested = bool(cold_verification_requested)
            if cold_workspace_target is not ...:
                runtime.cold_workspace_target = cold_workspace_target  # type: ignore[assignment]
            if interactive_access_authorized is not None:
                runtime.interactive_access_authorized = bool(
                    interactive_access_authorized
                )

    async def _set_runtime_page(self, runtime: _AuthBrowserRuntime, page: Any | None) -> None:
        async with self._lock:
            runtime_is_current = (
                self._runtimes.get(runtime.auth_session_id) is runtime
            )
            runtime_stopping = bool(runtime.stopping)
            previous_page = runtime.page
            previous_page_present = previous_page is not None
            same_object_as_previous = page is previous_page
            update_applied = bool(
                runtime_is_current and (page is None or not runtime_stopping)
            )
            if update_applied:
                runtime.page = page
        if runtime.connect_engine == "raw_chrome":
            _log_auth_event(
                "controlled_page_runtime_update",
                runtime=runtime,
                runtime_is_current=runtime_is_current,
                runtime_stopping=runtime_stopping,
                page_present=page is not None,
                update_applied=update_applied,
                previous_page_present=previous_page_present,
                same_object_as_previous=same_object_as_previous,
            )

    def _prune_finished_locked(self) -> None:
        now = _as_utc(self._clock()) or _utc_now()
        expired_ids = [
            auth_session_id
            for auth_session_id, runtime in self._runtimes.items()
            if runtime.expires_at <= now and (runtime.task is None or runtime.task.done())
        ]
        for auth_session_id in expired_ids:
            self._runtimes.pop(auth_session_id, None)


async def detect_1688_auth_page_state(page: Any) -> AuthBrowserPublicStatus:
    return (await inspect_1688_auth_page(page)).status


async def inspect_1688_auth_page(
    page: Any,
    *,
    auth_flow_started: bool = False,
    qr_scanned_seen: bool = False,
    surface_type: Literal["page", "frame"] = "page",
) -> AuthPageDetection:
    raw_current_url = str(getattr(page, "url", "") or "")
    parsed = urlparse(raw_current_url)
    current_url = _sanitize_auth_url(raw_current_url)
    url_metadata = _safe_auth_url_metadata(raw_current_url)
    cold_workspace_target, cold_workspace_target_status = _validated_cold_workspace_target(
        raw_current_url
    )
    scheme = (parsed.scheme or "").casefold()
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    body_text = await _safe_body_text(page)
    compact_body = re.sub(r"\s+", "", body_text).casefold()
    page_title = await _safe_page_title(page)
    compact_title = re.sub(r"\s+", "", page_title or "").casefold()
    title_category = _safe_title_category(page_title)
    security_dom_evidence, email_dom_evidence = await _challenge_dom_evidence(page)
    captcha_evidence = await _captcha_evidence(page)
    security_text_evidence = tuple(
        f"text_{key}"
        for key, marker in _SECURITY_CHALLENGE_TEXT_MARKERS
        if marker in compact_body
    )
    email_text_evidence = tuple(
        f"text_{key}"
        for key, marker in _EMAIL_CHALLENGE_TEXT_MARKERS
        if marker in compact_body
    )
    security_title_evidence = tuple(
        key
        for key, marker in _SECURITY_CHALLENGE_TITLE_MARKERS
        if marker in compact_title
    )
    email_title_evidence = tuple(
        key
        for key, marker in _EMAIL_CHALLENGE_TITLE_MARKERS
        if marker in compact_title
    )
    url_target = f"{host}{path}"
    security_url_evidence = tuple(
        f"url_{marker}"
        for marker in _SECURITY_CHALLENGE_URL_MARKERS
        if marker in url_target
    )
    strong_unusual_login_url = (
        host == "login.taobao.com"
        and path.rstrip("/") == "/member/login_unusual.htm"
    )
    if strong_unusual_login_url:
        security_url_evidence = (*security_url_evidence, "url_login_unusual")
    if host in {"passport.taobao.com", "aq.taobao.com", "sec.taobao.com"}:
        security_url_evidence = (*security_url_evidence, "url_security_host")
    account_selection_evidence = tuple(
        "text_account_selection"
        for marker in _POST_OTP_ACCOUNT_SELECTION_MARKERS
        if marker in compact_body
    )[:1]
    consent_evidence = tuple(
        "text_consent"
        for marker in _POST_OTP_CONSENT_MARKERS
        if marker in compact_body
    )[:1]
    sms_challenge_evidence = tuple(
        "text_sms_verification"
        for marker in _POST_OTP_SMS_CHALLENGE_MARKERS
        if marker in compact_body
    )[:1]
    phone_binding_detected = False
    phone_binding_evidence: tuple[str, ...] = ()
    if _PHONE_BINDING_LABEL in compact_body:
        binding_surface = await _phone_binding_surface_evidence(
            surface_type,
            page,
            surface_identity_category=(
                "page_main_document"
                if surface_type == "page"
                else "descendant_frame"
            ),
            compact_body=compact_body,
        )
        page_root_rejections = _phone_binding_page_root_rejection_categories(
            [binding_surface],
            canonical_surface_count=1,
            competing_challenge_categories=(),
        )
        phone_binding_detected = bool(
            binding_surface.detected or not page_root_rejections
        )
        if phone_binding_detected:
            phone_binding_evidence = ("structural_phone_binding",)
    email_text_keys = set(email_text_evidence)
    email_text_detected = (
        "text_email_verification" in email_text_keys
        or {
            "text_request_code",
            "text_six_digit_code",
        }.issubset(email_text_keys)
    )
    email_challenge_detected = bool(
        email_text_detected
        or email_title_evidence
        or (email_dom_evidence and (security_text_evidence or security_url_evidence))
    )
    masked_email = (
        _extract_visible_masked_email(body_text)
        if email_challenge_detected
        else None
    )
    competing_security_challenge_detected = bool(
        strong_unusual_login_url
        or email_challenge_detected
        or captcha_evidence
        or account_selection_evidence
        or consent_evidence
        or sms_challenge_evidence
        or security_text_evidence
        or security_title_evidence
        or (security_url_evidence and (security_dom_evidence or email_dom_evidence))
    )
    security_challenge_detected = bool(
        phone_binding_detected or competing_security_challenge_detected
    )
    challenge_evidence = tuple(
        dict.fromkeys(
            (
                *security_text_evidence,
                *email_text_evidence,
                *security_title_evidence,
                *email_title_evidence,
                *security_url_evidence,
                *security_dom_evidence,
                *email_dom_evidence,
                *captcha_evidence,
                *account_selection_evidence,
                *consent_evidence,
                *sms_challenge_evidence,
                *phone_binding_evidence,
            )
        )
    )

    login_ui_visible = any(marker in compact_body for marker in _LOGIN_UI_MARKERS)
    login_required_ui_visible = any(
        marker in compact_body for marker in _LOGIN_REQUIRED_UI_MARKERS
    )
    is_login_host = host in {"login.1688.com", "login.taobao.com"}
    qr_state_text = _matched_qr_state_text(compact_body)
    phone_confirmation_pending = any(
        marker in compact_body for marker in _PHONE_CONFIRMATION_MARKERS
    )
    qr_scanned = phone_confirmation_pending or any(
        marker in compact_body for marker in _QR_SCANNED_SUCCESS_MARKERS
    )
    qr_expired = any(marker in compact_body for marker in _QR_EXPIRED_MARKERS)
    challenge_marker_categories = tuple(
        dict.fromkeys(
            (
                *(
                    ("login_form",)
                    if login_ui_visible or login_required_ui_visible or is_login_host
                    else ()
                ),
                *(("qr",) if qr_state_text or "扫码登录" in compact_body else ()),
                *(
                    ("slider",)
                    if any("slider" in marker for marker in captcha_evidence)
                    else ("captcha",)
                    if captcha_evidence
                    else ()
                ),
                *(("phone_binding",) if phone_binding_detected else ()),
                *(("email_verification",) if email_challenge_detected else ()),
                *(("sms_verification",) if sms_challenge_evidence else ()),
                *(("unusual_login",) if strong_unusual_login_url else ()),
                *(("account_selection",) if account_selection_evidence else ()),
                *(("consent",) if consent_evidence else ()),
            )
        )
    )
    rendering = await _safe_auth_rendering_diagnostics(
        page,
        body_text=body_text,
        compact_body=compact_body,
        page_title=page_title,
        challenge_marker_categories=challenge_marker_categories,
    )

    def detection(
        status: AuthBrowserPublicStatus,
        *,
        qr_scanned_value: bool = False,
        phone_confirmation_pending_value: bool = False,
        reason: str,
        qr_state_text_value: str | None = None,
        positive_evidence: tuple[str, ...] = (),
        security_challenge_detected_value: bool = False,
        email_challenge_detected_value: bool = False,
        challenge_evidence_value: tuple[str, ...] = (),
        masked_email_value: str | None = None,
    ) -> AuthPageDetection:
        return AuthPageDetection(
            status=status,
            current_url=current_url,
            qr_scanned=qr_scanned_value,
            phone_confirmation_pending=phone_confirmation_pending_value,
            reason=reason,
            qr_state_text=qr_state_text_value,
            security_challenge_detected=security_challenge_detected_value,
            email_challenge_detected=email_challenge_detected_value,
            challenge_evidence=challenge_evidence_value,
            page_title=page_title,
            masked_email=masked_email_value,
            positive_evidence=positive_evidence,
            url_host_category=url_metadata["host_category"],
            url_path_category=url_metadata["path_category"],
            url_query_present=url_metadata["query_present"],
            url_security_token_redacted=url_metadata["security_token_redacted"],
            workspace_path_rule_category=url_metadata[
                "workspace_path_rule_category"
            ],
            workspace_path_normalization_category=url_metadata[
                "workspace_path_normalization_category"
            ],
            workspace_query_category=url_metadata["workspace_query_category"],
            workspace_query_parameter_count=url_metadata[
                "workspace_query_parameter_count"
            ],
            workspace_query_value_length_bucket=url_metadata[
                "workspace_query_value_length_bucket"
            ],
            workspace_query_value_character_class_category=url_metadata[
                "workspace_query_value_character_class_category"
            ],
            title_category=title_category,
            rendering=rendering,
            cold_workspace_target=cold_workspace_target,
            cold_workspace_target_status_category=cold_workspace_target_status,
        )

    if security_challenge_detected:
        challenge_status: AuthBrowserPublicStatus = (
            "email_verification_required"
            if email_challenge_detected
            else "phone_binding_required"
            if phone_binding_detected and not competing_security_challenge_detected
            else "security_verification_required"
        )
        return detection(
            status=(
                challenge_status
            ),
            qr_scanned_value=bool(qr_scanned_seen or qr_scanned),
            reason=challenge_status,
            qr_state_text_value=qr_state_text,
            security_challenge_detected_value=True,
            email_challenge_detected_value=email_challenge_detected,
            challenge_evidence_value=challenge_evidence,
            masked_email_value=masked_email,
        )

    cookies = await _safe_cookies(page)
    cookie_names = {
        str(cookie.get("name") or "").casefold()
        for cookie in cookies
        if isinstance(cookie, dict) and str(cookie.get("value") or "").strip()
    }
    has_connected_cookie_hint = bool(cookie_names & _CONNECTED_COOKIE_NAMES)
    has_logout_text = _CONNECTED_TEXT_MARKERS[0] in compact_body
    has_account_center_text = any(
        marker in compact_body for marker in _CONNECTED_TEXT_MARKERS[1:]
    )
    has_auth_success_text = any(marker in compact_body for marker in _AUTH_SUCCESS_TEXT_MARKERS)
    looks_like_chat = host == "air.1688.com" and (
        any(marker in compact_body for marker in _CHAT_TEXT_MARKERS)
        or "def_cbu_web_im" in path
        or "ocms-fusion-components-1688" in path
    )
    is_1688_page = host == "1688.com" or host.endswith(".1688.com")
    workspace_heading_or_title_evidence = tuple(
        marker
        for marker, matched in (
            ("buyer_workspace_title", _is_buyer_workspace_title(page_title)),
            (
                "buyer_workspace_heading",
                _BUYER_WORKSPACE_TITLE_MARKER in compact_body,
            ),
        )
        if matched
    )
    workspace_additional_evidence = tuple(
        dict.fromkeys(
            category
            for category, marker in _BUYER_WORKSPACE_ADDITIONAL_MARKERS
            if marker in compact_body
        )
    )
    buyer_workspace_evidence = (
        *workspace_heading_or_title_evidence,
        *workspace_additional_evidence,
    )
    strict_buyer_workspace_authenticated = bool(
        scheme == "https"
        and host == "work.1688.com"
        and url_metadata["path_category"] == "buyer_workspace"
        and workspace_heading_or_title_evidence
        and workspace_additional_evidence
    )

    if qr_expired:
        return detection(
            "waiting_for_scan",
            reason="qr_expired",
            qr_state_text_value=qr_state_text,
        )
    if qr_scanned:
        return detection(
            "waiting_for_phone_confirm",
            qr_scanned_value=True,
            phone_confirmation_pending_value=phone_confirmation_pending,
            reason="qr_scanned_waiting_phone_confirmation",
            qr_state_text_value=qr_state_text,
        )
    if login_required_ui_visible:
        return detection(
            "login_required",
            qr_scanned_value=qr_scanned,
            reason="login_required_ui_visible",
        )
    if login_ui_visible or is_login_host:
        return detection("waiting_for_scan", reason="login_form_visible")
    if strict_buyer_workspace_authenticated:
        return detection(
            "connected",
            qr_scanned_value=qr_scanned,
            reason="work_1688_buyer_workspace_authenticated",
            positive_evidence=buyer_workspace_evidence,
        )
    if is_1688_page:
        if looks_like_chat:
            return detection(
                "connected",
                qr_scanned_value=qr_scanned,
                reason="authenticated_page_found",
                positive_evidence=("authenticated_chat_surface",),
            )
        if has_logout_text:
            return detection(
                "connected",
                qr_scanned_value=qr_scanned,
                reason="authenticated_navigation_found",
                positive_evidence=("authenticated_logout_control",),
            )
    if has_auth_success_text:
        return detection(
            "login_required",
            qr_scanned_value=qr_scanned,
            reason="auth_success_hint_only",
        )
    if has_connected_cookie_hint:
        return detection(
            "login_required",
            qr_scanned_value=qr_scanned,
            reason="authenticated_cookie_hint_only",
        )
    if has_account_center_text:
        return detection(
            "login_required",
            qr_scanned_value=qr_scanned,
            reason="authenticated_navigation_hint_only",
        )
    return detection("login_required", reason="authenticated_state_not_found")


def _auth_chat_capability_probe_is_eligible(detection: AuthPageDetection) -> bool:
    """Keep visible login and challenge states user-controlled and untouched."""
    if detection.status in _SECURITY_CHALLENGE_STATUSES:
        return False
    if detection.reason == "work_1688_buyer_workspace_authenticated":
        return False
    if detection.status in {"waiting_for_scan", "waiting_for_phone_confirm"}:
        return False
    if detection.reason == "login_required_ui_visible":
        return False
    return detection.url_host_category not in {"login_1688", "login_taobao"}


def _auth_chat_capability_is_explicit_reauth_gate(
    detection: AuthPageDetection,
) -> bool:
    return bool(
        detection.url_host_category in {"login_1688", "login_taobao"}
        or detection.status in {"waiting_for_scan", "waiting_for_phone_confirm"}
        or detection.reason in {"login_form_visible", "login_required_ui_visible"}
    )


def _strict_auth_chat_capability_webim_route(
    value: Any,
    *,
    expected_path: str,
) -> bool:
    try:
        parsed = urlparse(str(value or ""))
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme.casefold() == "https"
        and (parsed.hostname or "").casefold() == "air.1688.com"
        and port in {None, 443}
        and parsed.username is None
        and parsed.password is None
        and not parsed.params
        and not parsed.query
        and (parsed.path or "").casefold() == expected_path
    )


async def _auth_chat_capability_terminal_result(
    surface: Any,
    *,
    surface_type: Literal["page", "frame"] = "page",
) -> _AuthChatCapabilityProbeResult | None:
    detection = await inspect_1688_auth_page(
        surface,
        auth_flow_started=True,
        surface_type=surface_type,
    )
    if detection.status in _SECURITY_CHALLENGE_STATUSES:
        return _AuthChatCapabilityProbeResult(
            outcome="security_challenge",
            reason="security_challenge_detected",
            detection=detection,
            preserve_probe_pages=True,
        )
    if _auth_chat_capability_is_explicit_reauth_gate(detection):
        return _AuthChatCapabilityProbeResult(
            outcome="reauth_required",
            reason="login_or_registration_gate_detected",
            detection=detection,
            preserve_probe_pages=True,
        )
    return None


async def _auth_chat_capability_readable_body_text(frame: Any) -> str | None:
    try:
        body = frame.locator("body")
        count = getattr(body, "count", None)
        if callable(count) and await count() < 1:
            return None
        return str(await body.inner_text(timeout=1_000) or "")
    except Exception:
        return None


async def _auth_chat_capability_visible_contenteditable_count(frame: Any) -> int:
    try:
        candidates = frame.locator("[contenteditable='true']")
        count = min(await candidates.count(), 8)
    except Exception:
        return 0
    visible = 0
    for index in range(count):
        try:
            if await candidates.nth(index).is_visible(timeout=1_000):
                visible += 1
        except Exception:
            continue
    return visible


async def _auth_chat_capability_input_count(frame: Any) -> int:
    try:
        return min(await frame.locator("input").count(), 8)
    except Exception:
        return 0


async def _auth_chat_capability_webim_core_result(
    probe_page: Any,
) -> tuple[
    _AuthChatCapabilityProbeResult | None,
    _AuthChatCapabilityProbeObservation,
]:
    core_seen = False
    core_frame_live = False
    core_detached = False
    core_body_unreadable = False
    body_readable = False
    webim_dom_marker_present = False
    visible_contenteditable_count = 0
    input_count = 0

    def observation(reason: str) -> _AuthChatCapabilityProbeObservation:
        return _AuthChatCapabilityProbeObservation(
            core_seen=core_seen,
            core_frame_live=core_frame_live,
            body_readable=body_readable,
            webim_dom_marker_present=webim_dom_marker_present,
            visible_contenteditable_count=visible_contenteditable_count,
            input_count=input_count,
            reason=reason,
        )

    if not _strict_auth_chat_capability_webim_route(
        getattr(probe_page, "url", ""),
        expected_path=_AUTH_CHAT_CAPABILITY_WEBIM_OUTER_PATH,
    ):
        return None, observation("webim_outer_route_unconfirmed")
    try:
        frames = tuple(getattr(probe_page, "frames", ()) or ())
    except Exception:
        frames = ()
    for frame in frames:
        if not _strict_auth_chat_capability_webim_route(
            getattr(frame, "url", ""),
            expected_path=_AUTH_CHAT_CAPABILITY_WEBIM_CORE_PATH,
        ):
            continue
        core_seen = True
        if not _auth_frame_is_live(frame):
            core_detached = True
            core_frame_live = False
            continue
        core_frame_live = True
        terminal_result = await _auth_chat_capability_terminal_result(
            frame,
            surface_type="frame",
        )
        if terminal_result is not None:
            return terminal_result, observation(terminal_result.reason)
        body_text = await _auth_chat_capability_readable_body_text(frame)
        if not _auth_frame_is_live(frame):
            core_detached = True
            core_frame_live = False
            continue
        if body_text is None:
            core_body_unreadable = True
            continue
        body_readable = True
        compact_body = re.sub(r"\s+", "", body_text).casefold()
        # Diagnostic-only: localized visible text is not authentication evidence.
        has_webim_dom = any(
            marker in compact_body for marker in _AUTH_CHAT_CAPABILITY_WEBIM_DOM_MARKERS
        )
        webim_dom_marker_present = has_webim_dom
        visible_contenteditable_count = (
            await _auth_chat_capability_visible_contenteditable_count(frame)
        )
        input_count = await _auth_chat_capability_input_count(frame)
        has_composer = visible_contenteditable_count >= 1
        has_expected_inputs = input_count >= 2
        if not _auth_frame_is_live(frame):
            core_detached = True
            core_frame_live = False
            continue
        if has_composer and has_expected_inputs:
            detection = await inspect_1688_auth_page(
                frame,
                auth_flow_started=True,
                surface_type="frame",
            )
            if not _auth_frame_is_live(frame):
                core_detached = True
                core_frame_live = False
                continue
            result = _AuthChatCapabilityProbeResult(
                outcome="connected",
                reason="authenticated_webim_core_composer_and_inputs",
                detection=detection,
            )
            return result, observation(result.reason)
    if core_detached:
        return None, observation("webim_core_frame_detached")
    if not core_seen:
        return None, observation("webim_core_frame_missing")
    if core_body_unreadable:
        return None, observation("webim_core_body_unreadable")
    return None, observation("webim_core_auth_evidence_missing")


def _log_auth_chat_capability_probe_observation(
    *,
    attempt_number: int,
    observation: _AuthChatCapabilityProbeObservation,
    outcome: str,
) -> None:
    """Emit bounded WebIM probe diagnostics without retaining page content."""

    try:
        _log_auth_event(
            "authenticated_chat_capability_probe_observation",
            attempt_number=attempt_number,
            core_seen=observation.core_seen,
            core_frame_live=observation.core_frame_live,
            body_readable=observation.body_readable,
            webim_dom_marker_present=observation.webim_dom_marker_present,
            visible_contenteditable_count=min(
                max(0, int(observation.visible_contenteditable_count)),
                8,
            ),
            input_count=min(max(0, int(observation.input_count)), 8),
            inconclusive_reason=(
                observation.reason if outcome == "inconclusive" else "not_inconclusive"
            ),
            outcome=outcome,
        )
    except Exception:
        logger.info(
            "authenticated_chat_capability_probe_observability_failed "
            "error_category=logger_failure"
        )


def _auth_chat_capability_new_pages(
    context: Any,
    known_page_ids: set[int],
) -> tuple[Any, ...]:
    try:
        pages = tuple(getattr(context, "pages", ()) or ())
    except Exception:
        return ()
    return tuple(
        page
        for page in pages
        if id(page) not in known_page_ids and _auth_page_is_live(page)
    )


async def _close_auth_chat_capability_probe_pages(
    context: Any,
    known_page_ids: set[int],
    probe_page: Any | None,
) -> None:
    pages = list(_auth_chat_capability_new_pages(context, known_page_ids))
    if probe_page is not None and id(probe_page) not in known_page_ids:
        if not any(page is probe_page for page in pages):
            pages.append(probe_page)
    for page in reversed(pages):
        close = getattr(page, "close", None)
        if not callable(close):
            continue
        try:
            result = close(run_before_unload=False)
            if hasattr(result, "__await__"):
                await result
        except Exception:
            continue


async def _probe_authenticated_1688_chat_capability(
    primary_page: Any,
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> _AuthChatCapabilityProbeResult:
    """Bounded same-context capability probe. It never types, clicks, or sends."""
    initial_pages = _live_auth_context_pages(primary_page)
    existing_result = await _auth_chat_capability_terminal_result(primary_page)
    if existing_result is not None:
        return existing_result

    context = getattr(primary_page, "context", None)
    new_page = getattr(context, "new_page", None)
    if not callable(new_page):
        return _AuthChatCapabilityProbeResult(
            outcome="inconclusive",
            reason="controlled_context_unavailable",
        )
    known_page_ids = {id(page) for page in initial_pages}
    probe_page: Any | None = None
    preserve_probe_pages = False
    try:
        probe_page = await new_page()
        if probe_page is None or probe_page is primary_page or id(probe_page) in known_page_ids:
            return _AuthChatCapabilityProbeResult(
                outcome="inconclusive",
                reason="isolated_probe_tab_unavailable",
            )
        try:
            await probe_page.goto(
                _AUTH_CHAT_CAPABILITY_WEBIM_URL,
                wait_until="domcontentloaded",
                timeout=_AUTH_CHAT_CAPABILITY_PROBE_NAVIGATION_TIMEOUT_MS,
            )
        except Exception as exc:
            category = (
                "navigation_timeout"
                if "timeout" in exc.__class__.__name__.casefold()
                else "navigation_failed"
            )
            return _AuthChatCapabilityProbeResult(
                outcome="inconclusive",
                reason=category,
            )

        inconclusive_reason = "webim_core_frame_missing"
        for attempt in range(_AUTH_CHAT_CAPABILITY_PROBE_OBSERVATION_ATTEMPTS):
            attempt_number = attempt + 1
            terminal_result = await _auth_chat_capability_terminal_result(probe_page)
            if terminal_result is not None:
                _log_auth_chat_capability_probe_observation(
                    attempt_number=attempt_number,
                    observation=_AuthChatCapabilityProbeObservation(
                        core_seen=False,
                        core_frame_live=False,
                        body_readable=False,
                        webim_dom_marker_present=False,
                        visible_contenteditable_count=0,
                        input_count=0,
                        reason="not_inconclusive",
                    ),
                    outcome=terminal_result.outcome,
                )
                preserve_probe_pages = terminal_result.preserve_probe_pages
                return terminal_result
            result, observation = await _auth_chat_capability_webim_core_result(
                probe_page,
            )
            inconclusive_reason = observation.reason
            _log_auth_chat_capability_probe_observation(
                attempt_number=attempt_number,
                observation=observation,
                outcome=(result.outcome if result is not None else "inconclusive"),
            )
            if result is not None:
                preserve_probe_pages = result.preserve_probe_pages
                return result
            if attempt + 1 < _AUTH_CHAT_CAPABILITY_PROBE_OBSERVATION_ATTEMPTS:
                await sleep(_AUTH_CHAT_CAPABILITY_PROBE_OBSERVATION_DELAY_SECONDS)
        return _AuthChatCapabilityProbeResult(
            outcome="inconclusive",
            reason=inconclusive_reason,
        )
    finally:
        if not preserve_probe_pages:
            await _close_auth_chat_capability_probe_pages(
                context,
                known_page_ids,
                probe_page,
            )


async def detect_1688_qr_expired(page: Any) -> bool:
    body_text = await _safe_body_text(page)
    compact_body = re.sub(r"\s+", "", body_text)
    return any(marker in compact_body for marker in _QR_EXPIRED_MARKERS)


def _matched_qr_state_text(compact_body: str) -> str | None:
    matches = [
        marker
        for marker in (
            *_QR_EXPIRED_MARKERS,
            *_QR_SCANNED_SUCCESS_MARKERS,
            *_PHONE_CONFIRMATION_MARKERS,
        )
        if marker in compact_body
    ]
    if not matches:
        return None
    return " | ".join(dict.fromkeys(matches))[:160]


async def _safe_auth_rendering_diagnostics(
    surface: Any,
    *,
    body_text: str,
    compact_body: str,
    page_title: str | None,
    challenge_marker_categories: tuple[str, ...],
) -> _AuthRenderingDiagnostics:
    metrics: dict[str, Any] = {}
    evaluate = getattr(surface, "evaluate", None)
    if callable(evaluate):
        try:
            result = await evaluate(
                """() => {
                  /* auth_workspace_render_probe: categorical values only */
                  const body = document.body;
                  const visible = (node) => {
                    if (!node) return false;
                    const rect = node.getBoundingClientRect();
                    const style = getComputedStyle(node);
                    return rect.width > 0 && rect.height > 0
                      && style.display !== "none" && style.visibility !== "hidden";
                  };
                  const firstVisible = (selectors) => selectors
                    .map((selector) => document.querySelector(selector))
                    .find(visible);
                  const header = firstVisible([
                    "header", "[role='banner']", "[class*='header' i]",
                    "[class*='topbar' i]", "[class*='navbar' i]"
                  ]);
                  const main = firstVisible([
                    "main", "[role='main']", "[class*='workspace' i]",
                    "[class*='dashboard' i]", "[class*='content' i]"
                  ]);
                  const mainContentPresent = Boolean(
                    main && (
                      main.children.length > 2
                      || String(main.innerText || "").trim().length > 80
                    )
                  );
                  return {
                    ready_state: document.readyState,
                    body_present: Boolean(body),
                    body_child_count: body ? body.children.length : 0,
                    document_height: Math.max(
                      body ? body.scrollHeight : 0,
                      document.documentElement ? document.documentElement.scrollHeight : 0
                    ),
                    header_present: Boolean(header),
                    main_content_present: mainContentPresent
                  };
                }"""
            )
            if isinstance(result, dict):
                metrics = result
        except Exception:
            metrics = {}

    ready_state = str(metrics.get("ready_state") or "").casefold()
    if ready_state not in {"loading", "interactive", "complete"}:
        ready_state = "unavailable"

    body_present_value = metrics.get("body_present")
    if not isinstance(body_present_value, bool):
        try:
            body_locator = surface.locator("body")
            body_present_value = bool(await body_locator.count())
        except Exception:
            body_present_value = bool(body_text)
    body_present = bool(body_present_value)
    body_child_count = max(0, _safe_int(metrics.get("body_child_count")))
    visible_text_length = len(str(body_text or "").strip())
    document_height = max(0, _safe_int(metrics.get("document_height")))
    header_present = bool(metrics.get("header_present"))
    main_content_present = bool(metrics.get("main_content_present"))
    if not body_present or (body_child_count == 0 and visible_text_length == 0):
        visible_content_region = "blank"
    elif main_content_present:
        visible_content_region = "main_content_present"
    elif header_present:
        visible_content_region = "header_only"
    else:
        visible_content_region = "unknown"

    def marker_count(category: str) -> int:
        return sum(
            compact_body.count(marker)
            for marker_category, marker in _BUYER_WORKSPACE_ADDITIONAL_MARKERS
            if marker_category == category
        )

    return _AuthRenderingDiagnostics(
        document_ready_state=ready_state,
        body_present=body_present,
        body_child_count_bucket=_body_child_count_bucket(body_child_count),
        visible_body_text_length_bucket=_visible_text_length_bucket(
            visible_text_length
        ),
        document_height_bucket=_document_height_bucket(document_height),
        visible_content_region=visible_content_region,
        buyer_workspace_title_heading_marker_count=(
            int(_is_buyer_workspace_title(page_title))
            + compact_body.count(_BUYER_WORKSPACE_TITLE_MARKER)
        ),
        authenticated_account_avatar_marker_count=marker_count(
            "authenticated_account_control"
        ),
        authenticated_navigation_marker_count=(
            marker_count("authenticated_top_navigation")
            + marker_count("buyer_navigation")
        ),
        order_dashboard_marker_count=marker_count("buyer_order_dashboard"),
        login_challenge_marker_categories=challenge_marker_categories,
    )


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _body_child_count_bucket(value: int) -> str:
    if value <= 0:
        return "zero"
    if value <= 10:
        return "low"
    if value <= 50:
        return "medium"
    return "high"


def _visible_text_length_bucket(value: int) -> str:
    if value <= 0:
        return "empty"
    if value <= 80:
        return "very_low"
    if value <= 500:
        return "low"
    return "normal"


def _document_height_bucket(value: int) -> str:
    if value <= 0:
        return "unknown"
    if value < 500:
        return "short"
    if value < 1_500:
        return "medium"
    return "tall"


def _workspace_elapsed_time_bucket(value: float) -> str:
    if value <= 0:
        return "initial"
    if value < 5:
        return "under_5_seconds"
    if value < 10:
        return "5_to_10_seconds"
    if value <= 15:
        return "10_to_15_seconds"
    return "over_15_seconds"


def _work_1688_workspace_shell_is_unconfirmed(
    detection: AuthPageDetection,
) -> bool:
    return bool(
        detection.status == "login_required"
        and detection.reason
        in {
            "authenticated_cookie_hint_only",
            "authenticated_navigation_hint_only",
            "auth_success_hint_only",
            "authenticated_state_not_found",
        }
        and urlparse(detection.current_url).scheme.casefold() == "https"
        and detection.url_host_category == "work_1688"
        and detection.url_path_category == "buyer_workspace"
        and (
            detection.title_category == "buyer_workspace"
            or detection.rendering.buyer_workspace_title_heading_marker_count > 0
        )
    )


def _work_1688_workspace_recovery_reload_eligible(
    inspection: _AuthPageInspection,
) -> bool:
    detection = inspection.detection
    rendering = detection.rendering
    route_rule = _work_1688_buyer_workspace_route_rule(
        getattr(inspection.page, "url", "")
    )
    return bool(
        detection.status == "workspace_verification_pending"
        and detection.reason == "work_1688_workspace_incomplete_or_unconfirmed"
        and route_rule.accepted
        and not route_rule.workspace_error
        and route_rule.rule_category == detection.workspace_path_rule_category
        and detection.url_host_category == "work_1688"
        and detection.url_path_category == "buyer_workspace"
        and rendering.buyer_workspace_title_heading_marker_count > 0
        and rendering.document_ready_state == "complete"
        and rendering.body_present
        and rendering.visible_content_region in {"blank", "header_only", "unknown"}
        and rendering.visible_body_text_length_bucket in {"empty", "very_low"}
        and rendering.authenticated_account_avatar_marker_count == 0
        and rendering.authenticated_navigation_marker_count == 0
        and rendering.order_dashboard_marker_count == 0
        and not detection.positive_evidence
        and not detection.qr_scanned
        and not inspection.qr_expired
        and not detection.phone_confirmation_pending
        and not detection.security_challenge_detected
        and not detection.email_challenge_detected
        and not detection.challenge_evidence
        and not rendering.login_challenge_marker_categories
    )


def _workspace_recovery_reload_log_fields(
    inspection: _AuthPageInspection,
    *,
    reload_attempt_count_category: str,
    result_category: str,
    reason_category: str | None = None,
) -> dict[str, Any]:
    detection = inspection.detection
    rendering = detection.rendering
    challenge_category = (
        "qr_expired"
        if inspection.qr_expired
        else "security"
        if detection.security_challenge_detected
        else "email"
        if detection.email_challenge_detected
        else "phone_confirmation"
        if detection.phone_confirmation_pending
        else "login"
        if rendering.login_challenge_marker_categories
        else "none"
    )
    content_completeness_category = (
        "complete"
        if rendering.visible_content_region == "main_content_present"
        and rendering.visible_body_text_length_bucket == "normal"
        else "incomplete"
    )
    return {
        "route_category": detection.workspace_path_rule_category,
        "reason_category": reason_category or detection.reason,
        "reload_attempt_count_category": reload_attempt_count_category,
        "document_state_category": rendering.document_ready_state,
        "content_completeness_category": content_completeness_category,
        "challenge_category": challenge_category,
        "result_category": result_category,
    }


def _cold_work_1688_workspace_shell_is_unconfirmed(
    detection: AuthPageDetection,
) -> bool:
    return bool(
        detection.status in {"login_required", "workspace_verification_pending"}
        and detection.reason
        in {
            "authenticated_cookie_hint_only",
            "cold_verification_pending",
        }
        and urlparse(detection.current_url).scheme.casefold() == "https"
        and detection.url_host_category == "work_1688"
        and detection.url_path_category == "buyer_workspace"
        and not detection.security_challenge_detected
        and not detection.rendering.login_challenge_marker_categories
    )


def _cold_detection_is_definitive_login_required(
    detection: AuthPageDetection,
) -> bool:
    return bool(
        detection.reason
        in {
            "login_required_ui_visible",
            "login_form_visible",
            "qr_expired",
            "qr_scanned_waiting_phone_confirmation",
        }
        or detection.url_host_category in {"login_1688", "login_taobao"}
    )


async def _inspect_auth_context_pages(
    primary_page: Any,
    *,
    auth_flow_started: bool,
    qr_scanned_seen: bool = False,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    capture_screenshot: bool = True,
    revalidate_stabilization: Callable[[], Awaitable[bool]] | None = None,
) -> _AuthPageInspection:
    delayed_sleep = sleep or asyncio.sleep
    elapsed_seconds = 0.0
    attempt = 1
    previous_surface_ids: tuple[int, ...] | None = None
    retained_classifications: list[_AuthSurfaceClassification] = []

    def replacement_observed() -> bool:
        nonlocal previous_surface_ids
        current_surface_ids = _live_auth_surface_ids(primary_page)
        changed = (
            previous_surface_ids is not None
            and current_surface_ids != previous_surface_ids
        )
        previous_surface_ids = current_surface_ids
        return changed

    async def require_current_stabilization() -> None:
        if (
            revalidate_stabilization is not None
            and not await revalidate_stabilization()
        ):
            raise _AuthWorkspaceStabilizationStopped(
                "auth session or runtime is no longer current"
            )

    inspection = await _inspect_auth_context_pages_once(
        primary_page,
        auth_flow_started=auth_flow_started,
        qr_scanned_seen=qr_scanned_seen,
        capture_screenshot=capture_screenshot,
        inspection_attempt=attempt,
        elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
        page_or_frame_replacement_observed=replacement_observed(),
    )
    retained_classifications.extend(inspection.surface_classifications)

    if inspection.detection.status == "security_verification_required":
        for delay_seconds in _CHALLENGE_REINSPECTION_DELAYS_SECONDS:
            await require_current_stabilization()
            await delayed_sleep(delay_seconds)
            await require_current_stabilization()
            elapsed_seconds += delay_seconds
            attempt += 1
            inspection = await _inspect_auth_context_pages_once(
                primary_page,
                auth_flow_started=auth_flow_started,
                qr_scanned_seen=qr_scanned_seen,
                capture_screenshot=capture_screenshot,
                inspection_attempt=attempt,
                elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
                page_or_frame_replacement_observed=replacement_observed(),
            )
            await require_current_stabilization()
            retained_classifications.extend(inspection.surface_classifications)
            if inspection.detection.status != "security_verification_required":
                break

    if _work_1688_workspace_shell_is_unconfirmed(inspection.detection):
        for delay_seconds in _WORKSPACE_STABILIZATION_DELAYS_SECONDS:
            await require_current_stabilization()
            await delayed_sleep(delay_seconds)
            await require_current_stabilization()
            elapsed_seconds += delay_seconds
            attempt += 1
            inspection = await _inspect_auth_context_pages_once(
                primary_page,
                auth_flow_started=auth_flow_started,
                qr_scanned_seen=qr_scanned_seen,
                capture_screenshot=capture_screenshot,
                inspection_attempt=attempt,
                elapsed_time_bucket=_workspace_elapsed_time_bucket(elapsed_seconds),
                page_or_frame_replacement_observed=replacement_observed(),
            )
            await require_current_stabilization()
            retained_classifications.extend(inspection.surface_classifications)
            if (
                inspection.detection.status == "connected"
                or inspection.detection.status in _SECURITY_CHALLENGE_STATUSES
                or not _work_1688_workspace_shell_is_unconfirmed(
                    inspection.detection
                )
            ):
                break

    if _work_1688_workspace_shell_is_unconfirmed(inspection.detection):
        inspection = replace(
            inspection,
            detection=replace(
                inspection.detection,
                status="workspace_verification_pending",
                reason="work_1688_workspace_incomplete_or_unconfirmed",
            ),
        )

    final_reason = inspection.detection.reason
    return replace(
        inspection,
        surface_classifications=tuple(
            replace(surface, selected_final_reason=final_reason)
            for surface in retained_classifications
        ),
    )


async def _inspect_auth_context_pages_once(
    primary_page: Any,
    *,
    auth_flow_started: bool,
    qr_scanned_seen: bool,
    capture_screenshot: bool,
    inspection_attempt: int = 1,
    elapsed_time_bucket: str = "initial",
    page_or_frame_replacement_observed: bool = False,
) -> _AuthPageInspection:
    best_page = primary_page
    best_detection: AuthPageDetection | None = None
    best_priority = (-1, -1)
    best_negative: tuple[Any, AuthPageDetection] | None = None
    best_negative_priority = 0
    priorities = {
        "email_verification_required": 8,
        "phone_binding_required": 7,
        "security_verification_required": 6,
        "connected": 5,
        "waiting_for_phone_confirm": 4,
        "waiting_for_scan": 3,
        "login_required": 2,
    }
    negative_priorities = {
        "email_verification_required": 8,
        "phone_binding_required": 7,
        "security_verification_required": 6,
        "qr_expired": 4,
        "qr_scanned_waiting_phone_confirmation": 3,
        "login_form_visible": 2,
        "login_required_ui_visible": 1,
    }

    live_pages = _live_auth_context_pages(primary_page)
    surface_classifications: list[_AuthSurfaceClassification] = []
    for page in live_pages:
        for surface_type, surface in _live_auth_page_surfaces(page):
            detection = await inspect_1688_auth_page(
                surface,
                auth_flow_started=auth_flow_started,
                qr_scanned_seen=qr_scanned_seen,
                surface_type=surface_type,
            )
            surface_classifications.append(
                _AuthSurfaceClassification(
                    surface_type=surface_type,
                    host_category=detection.url_host_category,
                    path_category=detection.url_path_category,
                    title_category=detection.title_category,
                    query_present=detection.url_query_present,
                    security_token_redacted=detection.url_security_token_redacted,
                    classification=detection.status,
                    decision=detection.reason,
                    matched_markers=(
                        detection.challenge_evidence
                        if detection.security_challenge_detected
                        else detection.positive_evidence
                    ),
                    inspection_attempt=inspection_attempt,
                    elapsed_time_bucket=elapsed_time_bucket,
                    page_or_frame_replacement_observed=(
                        page_or_frame_replacement_observed
                    ),
                    rendering=detection.rendering,
                )
            )
            if (
                surface_type == "frame"
                and detection.status not in _SECURITY_CHALLENGE_STATUSES
                and detection.reason != "work_1688_buyer_workspace_authenticated"
            ):
                continue
            negative_priority = (
                negative_priorities.get(detection.reason, 0)
                if _auth_negative_surface_is_relevant(detection)
                else 0
            )
            if negative_priority > best_negative_priority:
                best_negative = (page, detection)
                best_negative_priority = negative_priority
            priority = (
                priorities.get(detection.status, 0),
                1 if _work_1688_workspace_shell_is_unconfirmed(detection) else 0,
            )
            if priority > best_priority:
                best_page = page
                best_detection = detection
                best_priority = priority

    if best_negative is not None:
        best_page, best_detection = best_negative

    if best_detection is None:
        best_detection = await inspect_1688_auth_page(
            primary_page,
            auth_flow_started=auth_flow_started,
            qr_scanned_seen=qr_scanned_seen,
        )
    return _AuthPageInspection(
        page=best_page,
        detection=best_detection,
        screenshot_png=(
            await _capture_screenshot(best_page)
            if capture_screenshot
            and best_detection.status not in _SECURITY_CHALLENGE_STATUSES
            else None
        ),
        qr_expired=await detect_1688_qr_expired(best_page),
        pages_count=len(live_pages),
        surface_classifications=tuple(surface_classifications),
    )


def _live_auth_context_pages(primary_page: Any) -> tuple[Any, ...]:
    pages: list[Any] = []
    try:
        context = getattr(primary_page, "context", None)
        candidates = list(getattr(context, "pages", ()) or ())
    except Exception:
        candidates = []

    for page in (primary_page, *candidates):
        if any(existing is page for existing in pages) or not _auth_page_is_live(page):
            continue
        pages.append(page)
    return tuple(pages) or (primary_page,)


def _live_auth_surface_ids(primary_page: Any) -> tuple[int, ...]:
    return tuple(
        id(surface)
        for page in _live_auth_context_pages(primary_page)
        for _surface_type, surface in _live_auth_page_surfaces(page)
    )


def _live_auth_page_surfaces(page: Any) -> tuple[tuple[Literal["page", "frame"], Any], ...]:
    surfaces: list[tuple[Literal["page", "frame"], Any]] = [("page", page)]
    try:
        frames = list(getattr(page, "frames", ()) or ())
    except Exception:
        frames = []
    for frame in frames:
        if any(existing is frame for _, existing in surfaces) or not _auth_frame_is_live(frame):
            continue
        surfaces.append(("frame", frame))
    return tuple(surfaces)


def _same_playwright_surface(left: Any, right: Any) -> bool:
    if left is right:
        return True
    left_impl = getattr(left, "_impl_obj", None)
    right_impl = getattr(right, "_impl_obj", None)
    return left_impl is not None and left_impl is right_impl


def _canonical_phone_binding_surfaces(page: Any) -> _CanonicalPhoneBindingSurfaceSet:
    raw_surfaces = _live_auth_page_surfaces(page)
    page_url_category = _post_otp_url_category(getattr(page, "url", ""))
    trusted_url_categories = {
        "alibaba_account_security",
        "taobao_security",
    }
    try:
        main_frame = getattr(page, "main_frame", None)
    except Exception:
        main_frame = None

    canonical: list[tuple[Literal["page", "frame"], Any, str]] = []
    deduplicated_count = 0
    for surface_type, surface in raw_surfaces:
        if (
            surface_type == "frame"
            and main_frame is not None
            and _same_playwright_surface(surface, main_frame)
            and page_url_category in trusted_url_categories
            and _post_otp_url_category(getattr(surface, "url", ""))
            == page_url_category
        ):
            # Playwright Page.locator() delegates to Page.main_frame.locator().
            # Retain the Page as the one logical main-document surface. Exact
            # heading/control multiplicity is still checked inside that document.
            deduplicated_count += 1
            continue
        canonical.append(
            (
                surface_type,
                surface,
                "page_main_document" if surface_type == "page" else "child_frame",
            )
        )

    return _CanonicalPhoneBindingSurfaceSet(
        surfaces=tuple(canonical),
        raw_surface_count=len(raw_surfaces),
        deduplicated_surface_count=deduplicated_count,
        canonicalization_category=(
            "page_main_frame_same_document" if deduplicated_count else "none"
        ),
    )


async def _resolve_email_otp_surface_target(
    primary_page: Any,
    *,
    action: Literal["request_code", "submit_code"],
) -> _EmailOtpSurfaceTarget:
    if action == "request_code":
        return await _resolve_email_code_request_target(primary_page)

    challenge_surfaces: list[tuple[str, str, Literal["page", "frame"], Any]] = []
    inspected_surfaces: list[dict[str, Any]] = []
    email_surface_seen = False
    for page_index, page in enumerate(_live_auth_context_pages(primary_page)):
        for surface_index, (surface_type, surface) in enumerate(_live_auth_page_surfaces(page)):
            surface_identity = f"page_{page_index}/{surface_type}_{surface_index}"
            surface_url = _sanitize_auth_url(getattr(surface, "url", ""))
            captcha_evidence = await _captcha_evidence(surface)
            if captcha_evidence:
                raise AuthBrowserEmailOtpError(
                    "email_otp_captcha_detected",
                    status="email_verification_required",
                    diagnostics={
                        "selected_frame_identity": surface_identity,
                        "selected_surface_url": surface_url,
                        "matched_marker_names": captcha_evidence,
                        "inspected_surfaces": tuple(inspected_surfaces),
                    },
                )
            detection = await inspect_1688_auth_page(
                surface,
                auth_flow_started=True,
                qr_scanned_seen=True,
            )
            surface_details = {
                "surface_identity": surface_identity,
                "surface_type": surface_type,
                "surface_url": surface_url,
                "title": await _safe_page_title(surface),
                "classification": detection.status,
                "same_challenge_surface": False,
            }
            inspected_surfaces.append(surface_details)
            if detection.status != "email_verification_required":
                continue
            email_surface_seen = True
            _, request_count, request_lookup_failed = await _locator_candidates_including_hidden(
                surface,
                _EMAIL_CODE_REQUEST_SELECTOR,
            )
            if request_lookup_failed and surface_type == "frame" and not _auth_frame_is_live(surface):
                raise AuthBrowserEmailOtpError(
                    "email_otp_frame_detached",
                    status="email_verification_required",
                    diagnostics={
                        "selected_frame_identity": surface_identity,
                        "selected_surface_url": surface_url,
                        "inspected_surfaces": tuple(inspected_surfaces),
                    },
                )
            compact_surface_body = re.sub(
                r"\s+",
                "",
                await _safe_body_text(surface),
            ).casefold()
            request_surface_evidence = bool(detection.masked_email) and (
                "text_request_code" in detection.challenge_evidence
                or request_count > 0
                or any(
                    marker.casefold() in compact_surface_body
                    for _, marker in _EMAIL_CODE_REQUEST_TEXT_MARKERS
                )
            )
            surface_details["same_challenge_surface"] = request_surface_evidence
            surface_details["request_control_candidate_count"] = request_count
            if request_surface_evidence:
                challenge_surfaces.append(
                    (surface_identity, surface_url, surface_type, surface)
                )

    surface_diagnostics = {"inspected_surfaces": tuple(inspected_surfaces)}
    if not email_surface_seen:
        raise AuthBrowserEmailOtpError(
            "email_otp_challenge_not_current",
            diagnostics=surface_diagnostics,
        )
    if not challenge_surfaces:
        raise AuthBrowserEmailOtpError(
            "email_otp_surface_not_found",
            status="email_verification_required",
            diagnostics=surface_diagnostics,
        )
    if len(challenge_surfaces) > 1:
        raise AuthBrowserEmailOtpError(
            "email_otp_surface_ambiguous",
            status="email_verification_required",
            diagnostics=surface_diagnostics,
        )

    surface_identity, surface_url, surface_type, surface = challenge_surfaces[0]
    inputs, input_raw_count, input_lookup_failed = await _locator_candidates_including_hidden(
        surface,
        _EMAIL_OTP_INPUT_SELECTOR,
    )
    if input_lookup_failed and surface_type == "frame" and not _auth_frame_is_live(surface):
        raise AuthBrowserEmailOtpError(
            "email_otp_frame_detached",
            status="email_verification_required",
            diagnostics={
                **surface_diagnostics,
                "selected_frame_identity": surface_identity,
                "selected_surface_url": surface_url,
            },
        )
    input_candidates: list[tuple[Any, dict[str, Any], tuple[str, ...]]] = []
    for locator in inputs:
        details, matched_markers = await _email_otp_input_details(
            locator,
            surface_identity=surface_identity,
        )
        if matched_markers:
            input_candidates.append((locator, details, matched_markers))
    input_details = tuple(item[1] for item in input_candidates)
    input_diagnostics = {
        **surface_diagnostics,
        "selected_frame_identity": surface_identity,
        "selected_surface_url": surface_url,
        "candidate_count": len(input_candidates),
        "candidate_details": input_details,
    }
    if input_raw_count > 20 or len(input_candidates) > 1:
        raise AuthBrowserEmailOtpError(
            "email_otp_input_ambiguous",
            status="email_verification_required",
            diagnostics=input_diagnostics,
        )
    if not input_candidates:
        raise AuthBrowserEmailOtpError(
            "email_otp_input_not_found",
            status="email_verification_required",
            diagnostics=input_diagnostics,
        )
    otp_input, otp_details, otp_markers = input_candidates[0]
    if not otp_details["visible"] or not otp_details["bounding_box_exists"]:
        raise AuthBrowserEmailOtpError(
            "email_otp_input_not_visible",
            status="email_verification_required",
            diagnostics=input_diagnostics,
        )
    if not otp_details["enabled"] or not otp_details["editable"]:
        raise AuthBrowserEmailOtpError(
            "email_otp_input_disabled",
            status="email_verification_required",
            diagnostics=input_diagnostics,
        )

    controls, control_raw_count, control_lookup_failed = await _locator_candidates_including_hidden(
        surface,
        _EMAIL_CODE_CONFIRM_SELECTOR,
    )
    if control_lookup_failed and surface_type == "frame" and not _auth_frame_is_live(surface):
        raise AuthBrowserEmailOtpError(
            "email_otp_frame_detached",
            status="email_verification_required",
            diagnostics=input_diagnostics,
        )
    otp_element_handle = await _locator_element_handle(otp_input)
    inspected_controls: list[tuple[Any, dict[str, Any], tuple[str, ...], int]] = []
    try:
        for control in controls:
            details, matched_markers, priority = await _email_otp_confirm_details(
                control,
                otp_element_handle=otp_element_handle,
                surface_identity=surface_identity,
            )
            inspected_controls.append((control, details, matched_markers, priority))
    finally:
        await _dispose_locator_handle(otp_element_handle)

    if surface_type == "frame" and not _auth_frame_is_live(surface):
        raise AuthBrowserEmailOtpError(
            "email_otp_frame_detached",
            status="email_verification_required",
            diagnostics=input_diagnostics,
        )

    strongest_priority = max((item[3] for item in inspected_controls), default=0)
    confirm_candidates = [
        item for item in inspected_controls if item[3] == strongest_priority and strongest_priority > 0
    ]
    selected_control_strategy = (
        str(confirm_candidates[0][1]["selection_strategy"])
        if len(confirm_candidates) == 1
        else "ambiguous"
        if len(confirm_candidates) > 1
        else "not_selected"
    )
    for _, details, _, priority in inspected_controls:
        details["selected"] = len(confirm_candidates) == 1 and priority == strongest_priority
        if priority < strongest_priority and priority > 0:
            details["rejection_reason"] = "weaker_than_selected_evidence"
        elif len(confirm_candidates) > 1 and priority == strongest_priority:
            details["rejection_reason"] = "ambiguous_equal_strength"
    control_details = tuple(item[1] for item in inspected_controls)
    candidate_details = (*input_details, *control_details)
    submit_capable_count = sum(bool(item[1]["submit_capable"]) for item in inspected_controls)
    same_form_submit_count = sum(
        bool(item[1]["submit_capable"] and item[1]["same_form"])
        for item in inspected_controls
    )
    visible_enabled_same_form_submit_count = sum(
        bool(
            item[1]["submit_capable"]
            and item[1]["same_form"]
            and item[1]["visible"]
            and item[1]["enabled"]
            and item[1]["bounding_box_exists"]
        )
        for item in inspected_controls
    )
    visible_enabled_same_container_submit_count = sum(
        bool(
            item[1]["submit_capable"]
            and item[1]["same_challenge_container"]
            and item[1]["visible"]
            and item[1]["enabled"]
            and item[1]["bounding_box_exists"]
        )
        for item in inspected_controls
    )
    for _, details, _, _ in inspected_controls:
        available_submit = bool(
            details["submit_capable"]
            and details["visible"]
            and details["enabled"]
            and details["bounding_box_exists"]
        )
        details["only_visible_enabled_submit_in_same_form"] = bool(
            available_submit
            and details["same_form"]
            and visible_enabled_same_form_submit_count == 1
        )
        details["only_visible_enabled_submit_in_same_container"] = bool(
            available_submit
            and details["same_challenge_container"]
            and visible_enabled_same_container_submit_count == 1
        )
    diagnostics = {
        **surface_diagnostics,
        "selected_frame_identity": surface_identity,
        "selected_surface_url": surface_url,
        "candidate_count": len(input_candidates) + len(confirm_candidates),
        "candidate_details": candidate_details,
        "same_surface_candidate_count": control_raw_count,
        "submit_capable_candidate_count": submit_capable_count,
        "same_form_submit_candidate_count": same_form_submit_count,
        "visible_enabled_same_form_submit_candidate_count": visible_enabled_same_form_submit_count,
        "selected_control_strategy": selected_control_strategy,
    }
    if control_raw_count > 20 or len(confirm_candidates) > 1:
        raise AuthBrowserEmailOtpError(
            "email_otp_confirm_ambiguous",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    if not confirm_candidates:
        raise AuthBrowserEmailOtpError(
            "email_otp_confirm_not_found",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    confirm_control, confirm_details, confirm_markers, _ = confirm_candidates[0]
    if not confirm_details["visible"] or not confirm_details["bounding_box_exists"]:
        raise AuthBrowserEmailOtpError(
            "email_otp_confirm_not_visible",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    if not confirm_details["enabled"]:
        raise AuthBrowserEmailOtpError(
            "email_otp_confirm_disabled",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    return _EmailOtpSurfaceTarget(
        surface_type=surface_type,
        surface=surface,
        otp_input=otp_input,
        confirm_control=confirm_control,
        matched_markers=(*otp_markers, *confirm_markers),
        surface_identity=surface_identity,
        surface_url=surface_url,
        candidate_count=len(input_candidates) + len(confirm_candidates),
        candidate_details=candidate_details,
        confirm_control_strategy=selected_control_strategy,
        same_surface_candidate_count=control_raw_count,
        submit_capable_candidate_count=submit_capable_count,
    )


async def _resolve_email_code_request_target(primary_page: Any) -> _EmailOtpSurfaceTarget:
    targets: list[_EmailOtpSurfaceTarget] = []
    candidate_details: list[dict[str, Any]] = []
    inspected_surface_urls: list[str] = []
    email_surface_seen = False
    candidate_count = 0

    for page_index, page in enumerate(_live_auth_context_pages(primary_page)):
        for surface_index, (surface_type, surface) in enumerate(_live_auth_page_surfaces(page)):
            surface_identity = f"page_{page_index}/{surface_type}_{surface_index}"
            surface_url = _sanitize_auth_url(getattr(surface, "url", ""))
            inspected_surface_urls.append(surface_url)
            captcha_evidence = await _captcha_evidence(surface)
            if captcha_evidence:
                raise AuthBrowserEmailOtpError(
                    "email_code_captcha_detected",
                    status="email_verification_required",
                    diagnostics={
                        "selected_frame_identity": surface_identity,
                        "selected_surface_url": surface_url,
                        "inspected_surface_urls": tuple(inspected_surface_urls),
                        "matched_marker_names": captcha_evidence,
                        "candidate_count": candidate_count,
                        "candidate_details": tuple(candidate_details),
                    },
                )
            detection = await inspect_1688_auth_page(
                surface,
                auth_flow_started=True,
                qr_scanned_seen=True,
            )
            if detection.status != "email_verification_required":
                continue
            email_surface_seen = True
            otp_inputs = await _visible_locator_candidates(surface, _EMAIL_OTP_INPUT_SELECTOR)
            same_challenge_surface = bool(detection.masked_email) and len(otp_inputs) == 1
            controls, raw_count, lookup_failed = await _locator_candidates_including_hidden(
                surface,
                _EMAIL_CODE_REQUEST_SELECTOR,
            )
            if lookup_failed and surface_type == "frame" and not _auth_frame_is_live(surface):
                raise AuthBrowserEmailOtpError(
                    "email_code_frame_detached",
                    status="email_verification_required",
                    diagnostics={
                        "selected_frame_identity": surface_identity,
                        "selected_surface_url": surface_url,
                        "inspected_surface_urls": tuple(inspected_surface_urls),
                        "candidate_count": candidate_count,
                        "candidate_details": tuple(candidate_details),
                    },
                )
            if raw_count > 20:
                raise AuthBrowserEmailOtpError(
                    "email_code_control_ambiguous",
                    status="email_verification_required",
                    diagnostics={
                        "selected_frame_identity": surface_identity,
                        "selected_surface_url": surface_url,
                        "inspected_surface_urls": tuple(inspected_surface_urls),
                        "candidate_count": raw_count,
                        "candidate_details": tuple(candidate_details),
                    },
                )
            for control in controls:
                matched_markers = await _email_code_request_marker_names(control)
                if not matched_markers:
                    continue
                details = await _email_code_control_details(
                    control,
                    surface_identity=surface_identity,
                    same_challenge_surface=same_challenge_surface,
                    matched_markers=matched_markers,
                )
                candidate_count += 1
                candidate_details.append(details)
                if same_challenge_surface:
                    targets.append(
                        _EmailOtpSurfaceTarget(
                            surface_type=surface_type,
                            surface=surface,
                            request_control=control,
                            matched_markers=matched_markers,
                            surface_identity=surface_identity,
                            surface_url=surface_url,
                        )
                    )

    diagnostics = {
        "inspected_surface_urls": tuple(inspected_surface_urls),
        "candidate_count": candidate_count,
        "candidate_details": tuple(candidate_details),
    }
    if not email_surface_seen:
        raise AuthBrowserEmailOtpError(
            "email_code_challenge_not_current",
            diagnostics=diagnostics,
        )
    if candidate_count > 1 or len(targets) > 1:
        raise AuthBrowserEmailOtpError(
            "email_code_control_ambiguous",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    if candidate_count == 0:
        raise AuthBrowserEmailOtpError(
            "email_code_control_not_found",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    if not targets:
        only = candidate_details[0]
        reason = (
            "email_code_control_not_visible"
            if not only["visible"] or not only["bounding_box_exists"]
            else "email_code_control_not_found"
        )
        raise AuthBrowserEmailOtpError(
            reason,
            status="email_verification_required",
            diagnostics=diagnostics,
        )

    target = targets[0]
    only = candidate_details[0]
    if not only["visible"] or not only["bounding_box_exists"]:
        raise AuthBrowserEmailOtpError(
            "email_code_control_not_visible",
            status="email_verification_required",
            diagnostics=diagnostics,
        )
    return replace(
        target,
        candidate_count=candidate_count,
        candidate_details=tuple(candidate_details),
    )


async def _locator_candidates_including_hidden(
    surface: Any,
    selector: str,
) -> tuple[list[Any], int, bool]:
    try:
        locator = surface.locator(selector)
        count_method = getattr(locator, "count", None)
        count = int(await count_method()) if callable(count_method) else 1
        if count < 1 or count > 20:
            return [], max(0, count), False
        candidates: list[Any] = []
        for index in range(count):
            nth = getattr(locator, "nth", None)
            candidates.append(nth(index) if callable(nth) else getattr(locator, "first", locator))
        return candidates, count, False
    except Exception:
        return [], 0, True


async def _email_code_request_marker_names(locator: Any) -> tuple[str, ...]:
    compact_values = await _locator_control_values(locator)
    return tuple(
        key
        for key, marker in _EMAIL_CODE_REQUEST_TEXT_MARKERS
        if any(marker in value for value in compact_values)
    )


async def _locator_control_values(locator: Any) -> tuple[str, ...]:
    values: list[str] = []
    inner_text = getattr(locator, "inner_text", None)
    if callable(inner_text):
        try:
            values.append(str(await inner_text(timeout=500) or ""))
        except Exception:
            pass
    get_attribute = getattr(locator, "get_attribute", None)
    if callable(get_attribute):
        for name in ("value", "aria-label"):
            try:
                values.append(str(await get_attribute(name, timeout=500) or ""))
            except Exception:
                pass
    return tuple(
        dict.fromkeys(re.sub(r"\s+", "", value) for value in values if value.strip())
    )


def _normalize_email_otp_confirm_label(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))


def _email_otp_confirm_label_category(value: Any) -> str:
    normalized = _normalize_email_otp_confirm_label(value)
    return next(
        (
            key
            for key, marker in _EMAIL_OTP_CONFIRM_TEXT_MARKERS
            if normalized == _normalize_email_otp_confirm_label(marker)
        ),
        "none",
    )


async def _email_otp_confirm_details(
    locator: Any,
    *,
    otp_element_handle: Any,
    surface_identity: str,
) -> tuple[dict[str, Any], tuple[str, ...], int]:
    visible_text = await _locator_inner_text(locator)
    value = await _locator_attribute(locator, "value")
    aria_label = await _locator_attribute(locator, "aria-label")
    title = await _locator_attribute(locator, "title")
    visible_label_category = _email_otp_confirm_label_category(visible_text)
    value_label_category = _email_otp_confirm_label_category(value)
    aria_label_category = _email_otp_confirm_label_category(aria_label)
    title_label_category = _email_otp_confirm_label_category(title)
    direct_categories = tuple(
        dict.fromkeys(
            category
            for category in (
                visible_label_category,
                value_label_category,
                aria_label_category,
                title_label_category,
            )
            if category != "none"
        )
    )
    structure = await _email_otp_confirm_structure(locator, otp_element_handle)
    descendant_category = str(structure.get("descendant_label_category") or "none")
    all_categories = list(direct_categories)
    if descendant_category != "none":
        all_categories.append(descendant_category)
    matched_markers = tuple(dict.fromkeys(all_categories))
    tag_name = await _locator_tag_name(locator)
    role = (await _locator_attribute(locator, "role") or "").casefold()
    input_type = (await _locator_attribute(locator, "type") or "").casefold()
    role_category = role if role in {"button", "link"} else "none" if not role else "other"
    type_category = (
        input_type
        if input_type in {"button", "submit"}
        else "none"
        if not input_type
        else "other"
    )
    allowed_direct_type = (
        tag_name in {"button", "a"}
        or role == "button"
        or (tag_name == "input" and input_type in {"submit", "button"})
    )
    same_form = bool(structure.get("same_form"))
    same_container = bool(structure.get("same_challenge_container"))
    different_form = bool(
        structure.get("form_associated")
        and structure.get("otp_form_associated")
        and not same_form
    )
    same_scope = (same_form or same_container) and not different_form
    descendant_clickable = bool(
        structure.get("descendant_label_match") and structure.get("clickable_ancestor")
    )
    submit_capable = bool(structure.get("submit_capable"))
    visible = await _locator_is_visible(locator)
    enabled = await _locator_is_enabled(locator)
    bounding_box_exists = await _locator_has_bounding_box(locator)
    priority = 0
    strategy = "not_selected"
    rejection_reason = "no_strong_confirmation_evidence"
    if different_form:
        rejection_reason = "different_form"
    elif not same_scope:
        rejection_reason = "different_challenge_container"
    elif direct_categories and allowed_direct_type:
        priority = 2
        strategy = "exact_normalized_label"
        rejection_reason = "none"
    elif descendant_clickable:
        priority = 2
        strategy = "descendant_text_clickable_ancestor"
        rejection_reason = "none"
    elif submit_capable and same_form and visible and enabled and bounding_box_exists:
        priority = 1
        strategy = "unique_same_form_submit"
        rejection_reason = "none"
    elif submit_capable and same_form:
        rejection_reason = "submit_control_unavailable"
    elif direct_categories:
        rejection_reason = "unsupported_control_type"

    details = {
        "candidate_kind": "confirm_control",
        "surface_identity": surface_identity,
        "tag": tag_name,
        "role": role_category,
        "type": type_category,
        "visible_label_category": visible_label_category,
        "value_label_category": value_label_category,
        "aria_label_category": aria_label_category,
        "title_label_category": title_label_category,
        "aria_title_label_category": (
            aria_label_category if aria_label_category != "none" else title_label_category
        ),
        "visible": visible,
        "enabled": enabled,
        "bounding_box_exists": bounding_box_exists,
        "same_challenge_surface": True,
        "same_form": same_form,
        "same_challenge_container": same_container,
        "form_associated": bool(structure.get("form_associated")),
        "submit_capable": submit_capable,
        "descendant_label_match": bool(structure.get("descendant_label_match")),
        "descendant_label_category": descendant_category,
        "clickable_ancestor": bool(structure.get("clickable_ancestor")),
        "matched_marker_names": matched_markers,
        "selection_strategy": strategy,
        "rejection_reason": rejection_reason,
    }
    return details, matched_markers, priority


async def _email_otp_confirm_structure(locator: Any, otp_element_handle: Any) -> dict[str, Any]:
    evaluate = getattr(locator, "evaluate", None)
    if not callable(evaluate) or otp_element_handle is None:
        return {}
    try:
        result = await evaluate(_EMAIL_OTP_CONFIRM_STRUCTURE_PROBE, otp_element_handle)
    except Exception:
        return {}
    return dict(result) if isinstance(result, dict) else {}


async def _locator_element_handle(locator: Any) -> Any:
    method = getattr(locator, "element_handle", None)
    if not callable(method):
        return None
    try:
        return await method(timeout=500)
    except Exception:
        return None


async def _dispose_locator_handle(handle: Any) -> None:
    method = getattr(handle, "dispose", None)
    if not callable(method):
        return
    try:
        await method()
    except Exception:
        pass


async def _locator_inner_text(locator: Any) -> str:
    method = getattr(locator, "inner_text", None)
    if not callable(method):
        return ""
    try:
        return str(await method(timeout=500) or "")
    except Exception:
        return ""


async def _locator_tag_name(locator: Any) -> str:
    evaluate = getattr(locator, "evaluate", None)
    if callable(evaluate):
        try:
            return str(
                await evaluate("element => String(element.tagName || '').toLowerCase()") or "unknown"
            )[:32]
        except Exception:
            pass
    return "unknown"


async def _email_otp_input_details(
    locator: Any,
    *,
    surface_identity: str,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    tag_name = "unknown"
    evaluate = getattr(locator, "evaluate", None)
    if callable(evaluate):
        try:
            tag_name = str(
                await evaluate("element => String(element.tagName || '').toLowerCase()") or "unknown"
            )[:32]
        except Exception:
            pass
    raw_input_type = await _locator_attribute(locator, "type")
    input_type = raw_input_type or "text"
    normalized_type = input_type.casefold()
    maxlength = await _locator_attribute(locator, "maxlength")
    inputmode = await _locator_attribute(locator, "inputmode")
    autocomplete = await _locator_attribute(locator, "autocomplete")
    placeholder = (await _locator_attribute(locator, "placeholder")) or ""
    name = (await _locator_attribute(locator, "name")) or ""
    element_id = (await _locator_attribute(locator, "id")) or ""
    compact_placeholder = re.sub(r"\s+", "", placeholder).casefold()
    identifier = f"{name} {element_id}".casefold()
    placeholder_category = (
        "verification_code"
        if any(marker in compact_placeholder for marker in ("\u9a8c\u8bc1\u7801", "verificationcode", "otp"))
        else "six_digit"
        if "6" in compact_placeholder
        else "none"
    )
    markers: list[str] = []
    if tag_name == "input" and normalized_type in {"text", "tel", "number", ""}:
        if (autocomplete or "").casefold() == "one-time-code":
            markers.append("autocomplete_one_time_code")
        if maxlength == "6":
            markers.append("maxlength_six")
        if (inputmode or "").casefold() in {"numeric", "decimal", "tel"}:
            markers.append("numeric_inputmode")
        if any(marker in identifier for marker in ("code", "otp", "verify")):
            markers.append("code_identifier")
        if placeholder_category != "none":
            markers.append(f"placeholder_{placeholder_category}")
    visible = await _locator_is_visible(locator)
    enabled = await _locator_is_enabled(locator)
    details = {
        "candidate_kind": "otp_input",
        "surface_identity": surface_identity,
        "tag": tag_name,
        "role": await _locator_attribute(locator, "role"),
        "type": raw_input_type,
        "maxlength": maxlength,
        "inputmode": inputmode,
        "autocomplete": autocomplete,
        "placeholder_category": placeholder_category,
        "visible": visible,
        "enabled": enabled,
        "editable": await _locator_is_editable(locator),
        "bounding_box_exists": await _locator_has_bounding_box(locator),
        "same_challenge_surface": True,
        "matched_marker_names": tuple(markers),
    }
    return details, tuple(markers)


async def _email_otp_context_captcha_evidence(primary_page: Any) -> tuple[str, ...]:
    evidence: list[str] = []
    for page_index, page in enumerate(_live_auth_context_pages(primary_page)):
        for surface_index, (surface_type, surface) in enumerate(_live_auth_page_surfaces(page)):
            for marker in await _captcha_evidence(surface):
                evidence.append(f"page_{page_index}/{surface_type}_{surface_index}:{marker}")
    return tuple(dict.fromkeys(evidence))


async def _email_otp_rejection_evidence(primary_page: Any) -> tuple[str | None, str]:
    compact_bodies = [
        re.sub(r"\s+", "", await _safe_body_text(surface)).casefold()
        for page in _live_auth_context_pages(primary_page)
        for _, surface in _live_auth_page_surfaces(page)
    ]
    for code, category, markers in (
        ("email_otp_expired", "expired_code_message", _EMAIL_OTP_EXPIRED_TEXT_MARKERS),
        (
            "email_otp_requested_again_required",
            "request_new_code_message",
            _EMAIL_OTP_REQUEST_AGAIN_TEXT_MARKERS,
        ),
        ("email_otp_rejected", "incorrect_code_message", _EMAIL_OTP_REJECTED_TEXT_MARKERS),
    ):
        if any(marker in body for _, marker in markers for body in compact_bodies):
            return code, category
    return None, "none"


async def _email_code_control_details(
    locator: Any,
    *,
    surface_identity: str,
    same_challenge_surface: bool,
    matched_markers: tuple[str, ...],
) -> dict[str, Any]:
    tag_name = "unknown"
    evaluate = getattr(locator, "evaluate", None)
    if callable(evaluate):
        try:
            tag_name = str(
                await evaluate("element => String(element.tagName || '').toLowerCase()") or "unknown"
            )[:32]
        except Exception:
            pass
    role = await _locator_attribute(locator, "role")
    input_type = await _locator_attribute(locator, "type")
    visible = await _locator_is_visible(locator)
    enabled = await _locator_is_enabled(locator)
    return {
        "surface_identity": surface_identity,
        "tag": tag_name,
        "role": role,
        "type": input_type,
        "visible": visible,
        "enabled": enabled,
        "bounding_box_exists": await _locator_has_bounding_box(locator),
        "same_challenge_surface": same_challenge_surface,
        "matched_marker_names": matched_markers,
    }


async def _locator_attribute(locator: Any, name: str) -> str | None:
    get_attribute = getattr(locator, "get_attribute", None)
    if not callable(get_attribute):
        return None
    try:
        value = re.sub(r"\s+", " ", str(await get_attribute(name, timeout=500) or "")).strip()
    except Exception:
        return None
    return value[:64] or None


async def _locator_is_visible(locator: Any) -> bool:
    method = getattr(locator, "is_visible", None)
    if not callable(method):
        return False
    try:
        return bool(await method(timeout=500))
    except Exception:
        return False


async def _locator_has_bounding_box(locator: Any) -> bool:
    method = getattr(locator, "bounding_box", None)
    if not callable(method):
        return False
    try:
        return await method(timeout=500) is not None
    except Exception:
        return False


async def _email_code_request_state(target: _EmailOtpSurfaceTarget) -> _EmailCodeRequestState:
    body = re.sub(r"\s+", " ", await _safe_body_text(target.surface)).strip()
    return _EmailCodeRequestState(
        control_values=await _locator_control_values(target.request_control),
        visible=await _locator_is_visible(target.request_control),
        enabled=await _locator_is_enabled(target.request_control),
        bounding_box_exists=await _locator_has_bounding_box(target.request_control),
        countdown_visible=bool(_EMAIL_CODE_REQUEST_COUNTDOWN_PATTERN.search(body)),
        success_markers=tuple(
            key for key, marker in _EMAIL_CODE_REQUEST_SUCCESS_MARKERS if marker in body
        ),
        captcha_markers=await _captcha_evidence(target.surface),
    )


async def _confirm_email_code_request(
    target: _EmailOtpSurfaceTarget,
    *,
    before: _EmailCodeRequestState,
    sleep: Callable[[float], Awaitable[None]],
) -> str:
    for delay in _EMAIL_CODE_REQUEST_CONFIRM_DELAYS_SECONDS:
        if delay > 0:
            await sleep(delay)
        if target.surface_type == "frame" and not _auth_frame_is_live(target.surface):
            return "frame_detached"
        current = await _email_code_request_state(target)
        if current.captcha_markers:
            return "captcha_detected"
        if not current.enabled and current.visible and current.bounding_box_exists:
            return "control_disabled"
        if current.countdown_visible and not before.countdown_visible:
            return "countdown_visible"
        if any(marker not in before.success_markers for marker in current.success_markers):
            return "success_marker_visible"
        if current.control_values and current.control_values != before.control_values:
            return "request_text_changed"
    return "not_confirmed"


async def _visible_locator_candidates(surface: Any, selector: str) -> list[Any]:
    try:
        locator = surface.locator(selector)
        count_method = getattr(locator, "count", None)
        count = int(await count_method()) if callable(count_method) else 1
    except Exception:
        return []
    if count < 1 or count > 20:
        return []
    candidates: list[Any] = []
    for index in range(count):
        try:
            nth = getattr(locator, "nth", None)
            candidate = nth(index) if callable(nth) else getattr(locator, "first", locator)
            if await candidate.is_visible(timeout=500):
                candidates.append(candidate)
        except Exception:
            continue
    return candidates


async def _locator_is_enabled(locator: Any) -> bool:
    method = getattr(locator, "is_enabled", None)
    if not callable(method):
        return True
    try:
        return bool(await method(timeout=500))
    except Exception:
        return False


async def _locator_is_editable(locator: Any) -> bool:
    method = getattr(locator, "is_editable", None)
    if not callable(method):
        return await _locator_is_enabled(locator)
    try:
        return bool(await method(timeout=500))
    except Exception:
        return False


async def _captcha_evidence(surface: Any) -> tuple[str, ...]:
    body = re.sub(r"\s+", "", await _safe_body_text(surface)).casefold()
    evidence = [
        f"text_{key}"
        for key, marker in _CAPTCHA_TEXT_MARKERS
        if marker in body
    ]
    for key, selector in _CAPTCHA_DOM_SELECTORS:
        if await _visible_locator_candidates(surface, selector):
            evidence.append(f"dom_{key}")
    return tuple(dict.fromkeys(evidence))


def _auth_frame_is_live(frame: Any) -> bool:
    is_detached = getattr(frame, "is_detached", None)
    if not callable(is_detached):
        return True
    try:
        return not bool(is_detached())
    except Exception:
        return False


def _auth_page_is_live(page: Any) -> bool:
    is_closed = getattr(page, "is_closed", None)
    if not callable(is_closed):
        return True
    try:
        return not bool(is_closed())
    except Exception:
        return False


def _validated_profile_dir(session: User1688AuthSessionView) -> Path:
    expected = Path(resolve_user_1688_profile_dir(session.telegram_user_id)).expanduser().resolve(strict=False)
    actual = Path(session.profile_dir).expanduser().resolve(strict=False)
    if actual != expected:
        raise ValueError("auth session profile does not match the configured per-user profile")
    return actual


def _connect_engine_for_user(
    telegram_user_id: int,
) -> Literal["playwright", "raw_chrome"]:
    identity = resolve_browser_profile_identity(telegram_user_id)
    if not identity.commercial:
        return "playwright"
    configured = getenv(
        "SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE",
        "raw_chrome",
    ).strip().casefold()
    if configured in {"", "raw_chrome", "uc"}:
        # Treat the retired UC setting as a migration alias. It never selects
        # undetected_chromedriver for commercial manual Connect.
        return "raw_chrome"
    if configured == "playwright":
        # Rollback/debug only. Phase 1 still prevents this path from promoting
        # a commercial session to production-connected truth.
        return "playwright"
    raise ValueError("commercial_1688_connect_engine_invalid")


def _safe_auth_browser_launch_failure_reason(exc: Exception) -> str | None:
    reason = browser_error_kind(exc)
    return reason if reason == "auth_browser_display_unavailable" else None


def _status_from_db_session(session: User1688AuthSessionView) -> AuthBrowserPublicStatus:
    status = str(session.status or "").strip()
    if status == User1688AuthSessionStatus.CONNECTED.value:
        return "connected"
    if status == User1688AuthSessionStatus.FAILED.value:
        return "failed"
    if status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value:
        post_otp_reason = _safe_post_otp_reason_code(
            getattr(session, "last_error", None)
        )
        if post_otp_reason == "email_otp_post_submit_phone_binding_required":
            return "phone_binding_required"
        if post_otp_reason == "email_otp_post_submit_phone_binding_ambiguous":
            return "security_verification_required"
        return "waiting"
    return "waiting"


def _runtime_view(
    runtime: _AuthBrowserRuntime,
    *,
    now: datetime | None = None,
) -> AuthBrowserStatusView:
    return AuthBrowserStatusView(
        auth_session_id=runtime.auth_session_id,
        status=runtime.status,
        screenshot_available=bool(runtime.screenshot_png),
        qr_expired=runtime.qr_expired,
        runtime_active=_runtime_is_active(runtime),
        last_error=runtime.error,
        current_url=runtime.current_url,
        qr_scanned=runtime.qr_scanned,
        phone_confirmation_pending=runtime.phone_confirmation_pending,
        login_detection_reason=runtime.login_detection_reason,
        pages_count=runtime.pages_count,
        qr_state_text=runtime.qr_state_text,
        security_challenge_detected=runtime.security_challenge_detected,
        email_challenge_detected=runtime.email_challenge_detected,
        masked_email=runtime.masked_email,
        email_code_request_cooldown_seconds=_email_code_cooldown_remaining(
            runtime,
            now=_as_utc(now) or _utc_now(),
        ),
        post_otp_reason_code=runtime.post_otp_reason_code,
        connect_engine=runtime.connect_engine,
        interactive_display=runtime.interactive_display,
        interactive_access_authorized=runtime.interactive_access_authorized,
        telegram_user_id=runtime.telegram_user_id,
        profile_dir=str(runtime.profile_dir),
    )


def _safe_post_otp_reason_code(value: Any) -> str | None:
    reason_code = str(value or "")
    return reason_code if reason_code in _EMAIL_OTP_POST_SUBMIT_REASON_CODES else None


def _safe_confirmation_strategy(value: Any) -> str:
    strategy = str(value or "")
    if strategy in {
        "exact_normalized_label",
        "descendant_text_clickable_ancestor",
        "unique_same_form_submit",
    }:
        return strategy
    return "not_selected"


def _post_otp_url_category(value: Any) -> str:
    parsed = urlparse(str(value or ""))
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    if not host:
        return "blank_or_relative"
    if host == "air.1688.com":
        return "authenticated_chat_candidate"
    if host == "work.1688.com":
        return "authenticated_account_candidate"
    if path.rstrip("/") == "/member/login_unusual.htm":
        return "unusual_login"
    if host in {
        "account.1688.com",
        "passport.1688.com",
        "account.alibaba.com",
        "accounts.alibaba.com",
        "passport.alibaba.com",
    }:
        return "alibaba_account_security"
    if host == "login.alibaba.com" and any(
        marker in path for marker in ("bind", "mobile", "phone", "security", "safe", "verify")
    ):
        return "alibaba_account_security"
    if host in {"login.1688.com", "login.taobao.com"}:
        return "login"
    if host in {"passport.taobao.com", "aq.taobao.com", "sec.taobao.com"}:
        return "taobao_security"
    if host == "1688.com" or host.endswith(".1688.com"):
        return "other_1688"
    if host == "taobao.com" or host.endswith(".taobao.com"):
        return "other_taobao"
    return "external_or_unknown"


def _post_otp_title_category(value: Any) -> str:
    compact = _normalize_phone_binding_label(value).casefold()
    if not compact:
        return "none"
    if _PHONE_BINDING_LABEL in compact:
        return "phone_binding"
    if any(marker in compact for _, marker in _EMAIL_CHALLENGE_TITLE_MARKERS):
        return "email_verification"
    if any(marker in compact for _, marker in _SECURITY_CHALLENGE_TITLE_MARKERS):
        return "security_verification"
    if any(marker in compact for _, marker in _CAPTCHA_TEXT_MARKERS):
        return "captcha"
    if "login" in compact or "\u767b\u5f55" in compact:
        return "login"
    if any(marker in compact for marker in _POST_OTP_ACCOUNT_SELECTION_MARKERS):
        return "account_selection"
    if any(marker in compact for marker in _POST_OTP_CONSENT_MARKERS):
        return "consent"
    return "other"


def _post_otp_warm_evidence_category(reason: Any) -> str:
    value = str(reason or "")
    if value == "authenticated_page_found":
        return "authenticated_chat_or_page"
    if value == "authenticated_navigation_found":
        return "authenticated_account_ui"
    return "other_strong_authenticated_evidence"


def _post_otp_status_for_reason(reason_code: str) -> AuthBrowserPublicStatus:
    if reason_code == "email_otp_post_submit_phone_binding_required":
        return "phone_binding_required"
    if reason_code == "email_otp_post_submit_phone_binding_ambiguous":
        return "security_verification_required"
    if reason_code == "email_otp_post_submit_phone_confirmation":
        return "waiting_for_phone_confirm"
    if reason_code == "email_otp_post_submit_login_page":
        return "login_required"
    if reason_code == "email_otp_post_submit_qr_returned":
        return "waiting_for_scan"
    return "security_verification_required"


def _live_frame_ids(primary_page: Any) -> tuple[int, ...]:
    return tuple(
        id(surface)
        for page in _live_auth_context_pages(primary_page)
        for surface_type, surface in _live_auth_page_surfaces(page)
        if surface_type == "frame"
    )


def _normalize_phone_binding_label(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))


def _phone_binding_control_is_actionable(
    *,
    tag: str,
    role: str,
    input_type: str,
) -> bool:
    return bool(
        tag in {"a", "button"}
        or role == "button"
        or (tag == "input" and input_type in {"button", "submit"})
    )


def _phone_binding_control_target_category(
    *,
    surface_url: Any,
    raw_target: Any,
) -> str:
    target = str(raw_target or "").strip()
    if not target:
        return "none"
    parsed_target = urlparse(target)
    if parsed_target.scheme and parsed_target.scheme.casefold() not in {"http", "https"}:
        return "not_categorizable"
    if target.startswith("#"):
        return "same_document"
    try:
        resolved = urljoin(str(surface_url or ""), target)
    except Exception:
        return "not_categorizable"
    parsed_resolved = urlparse(resolved)
    if parsed_resolved.scheme.casefold() not in {"http", "https"}:
        return "not_categorizable"
    return _post_otp_url_category(resolved)


async def _phone_binding_surface_evidence(
    surface_type: Literal["page", "frame"],
    surface: Any,
    *,
    surface_identity_category: str,
    compact_body: str,
) -> _PhoneBindingSurfaceEvidence:
    heading_candidates, _, _ = await _locator_candidates_including_hidden(
        surface,
        _PHONE_BINDING_HEADING_SELECTOR,
    )
    control_candidates, _, _ = await _locator_candidates_including_hidden(
        surface,
        _PHONE_BINDING_CONTROL_SELECTOR,
    )
    exact_headings = [
        locator
        for locator in heading_candidates
        if _normalize_phone_binding_label(await _locator_inner_text(locator))
        == _PHONE_BINDING_LABEL
    ]
    exact_controls: list[Any] = []
    for locator in control_candidates:
        values = list(await _locator_control_values(locator))
        title = await _locator_attribute(locator, "title")
        if title:
            values.append(title)
        if any(
            _normalize_phone_binding_label(value) == _PHONE_BINDING_LABEL
            for value in values
        ):
            exact_controls.append(locator)

    heading = exact_headings[0] if len(exact_headings) == 1 else None
    control = exact_controls[0] if len(exact_controls) == 1 else None
    heading_visible = bool(heading and await _locator_is_visible(heading))
    heading_bounding_box_exists = bool(
        heading and await _locator_has_bounding_box(heading)
    )
    control_visible = bool(control and await _locator_is_visible(control))
    control_enabled = bool(control and await _locator_is_enabled(control))
    control_bounding_box_exists = bool(
        control and await _locator_has_bounding_box(control)
    )
    control_tag = await _locator_tag_name(control) if control is not None else "none"
    role = (
        (await _locator_attribute(control, "role") or "").casefold()
        if control is not None
        else ""
    )
    input_type = (
        (await _locator_attribute(control, "type") or "").casefold()
        if control is not None
        else ""
    )
    control_role = role if role in {"button", "link"} else "none" if not role else "other"
    control_type = (
        input_type
        if input_type in {"button", "submit"}
        else "none"
        if not input_type
        else "other"
    )
    control_actionable = _phone_binding_control_is_actionable(
        tag=control_tag,
        role=role,
        input_type=input_type,
    )
    raw_control_target = None
    if control is not None:
        for attribute_name in ("href", "formaction", "action"):
            raw_control_target = await _locator_attribute(control, attribute_name)
            if raw_control_target:
                break
    control_target_category = _phone_binding_control_target_category(
        surface_url=getattr(surface, "url", ""),
        raw_target=raw_control_target,
    )
    structural_evidence: dict[str, Any] = {}
    heading_handle = await _locator_element_handle(heading) if heading is not None else None
    try:
        if control is not None and heading_handle is not None:
            evaluate = getattr(control, "evaluate", None)
            if callable(evaluate):
                try:
                    result = await evaluate(
                        _PHONE_BINDING_SAME_CONTAINER_PROBE,
                        heading_handle,
                    )
                    if isinstance(result, dict):
                        structural_evidence = result
                except Exception:
                    structural_evidence = {}
    finally:
        await _dispose_locator_handle(heading_handle)

    same_container = bool(structural_evidence.get("same_container"))
    candidate_root_tag = str(
        structural_evidence.get("candidate_root_tag") or "none"
    ).casefold()
    candidate_root_dom_depth = max(
        0,
        int(structural_evidence.get("candidate_root_dom_depth") or 0),
    )
    nearest_common_ancestor_category = str(
        structural_evidence.get("nearest_common_ancestor_category") or "none"
    )
    same_form = bool(structural_evidence.get("same_form"))
    form_conflict = bool(structural_evidence.get("form_conflict"))
    node_sets_overlap = bool(structural_evidence.get("node_sets_overlap"))
    canonical_heading_count = max(
        0,
        int(
            structural_evidence.get("canonical_heading_count")
            if structural_evidence
            else len(exact_headings)
        ),
    )
    canonical_control_count = max(
        0,
        int(
            structural_evidence.get("canonical_control_count")
            if structural_evidence
            else len(exact_controls)
        ),
    )
    heading_tag = (
        str(structural_evidence.get("heading_tag") or "none").casefold()
        if heading is not None
        else "none"
    )
    heading_role = (
        str(structural_evidence.get("heading_role") or "none").casefold()
        if heading is not None
        else "none"
    )
    heading_type = (
        str(structural_evidence.get("heading_type") or "none").casefold()
        if heading is not None
        else "none"
    )
    url_category = _post_otp_url_category(getattr(surface, "url", ""))
    trusted_account_security_page = url_category in {
        "alibaba_account_security",
        "taobao_security",
    }
    account_header_hint_category = (
        "account_header_hint_present"
        if any(marker in compact_body for marker in _CONNECTED_TEXT_MARKERS)
        else "none"
    )
    detected = bool(
        len(exact_headings) == 1
        and len(exact_controls) == 1
        and trusted_account_security_page
        and heading_visible
        and heading_bounding_box_exists
        and control_visible
        and control_enabled
        and control_bounding_box_exists
        and same_container
    )
    return _PhoneBindingSurfaceEvidence(
        surface_type=surface_type,
        surface_identity_category=surface_identity_category,
        url_category=url_category,
        heading_count=len(exact_headings),
        control_count=len(exact_controls),
        heading_tag=heading_tag,
        heading_role=heading_role,
        heading_type=heading_type,
        heading_visible=heading_visible,
        heading_bounding_box_exists=heading_bounding_box_exists,
        control_tag=control_tag,
        control_role=control_role,
        control_type=control_type,
        control_visible=control_visible,
        control_enabled=control_enabled,
        control_bounding_box_exists=control_bounding_box_exists,
        control_actionable=control_actionable,
        control_target_category=control_target_category,
        same_container=same_container,
        candidate_root_tag=candidate_root_tag,
        candidate_root_dom_depth=candidate_root_dom_depth,
        nearest_common_ancestor_category=nearest_common_ancestor_category,
        same_form=same_form,
        form_conflict=form_conflict,
        node_sets_overlap=node_sets_overlap,
        canonical_heading_count=canonical_heading_count,
        canonical_control_count=canonical_control_count,
        account_header_hint_category=account_header_hint_category,
        detected=detected,
    )


def _deduplicate_recognized_challenges(
    recognized_challenges: list[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    deduplicated: list[tuple[str, str]] = []
    seen_categories: set[str] = set()
    for category, reason in recognized_challenges:
        if category in seen_categories:
            continue
        seen_categories.add(category)
        deduplicated.append((category, reason))
    return tuple(deduplicated)


def _phone_binding_page_root_rejection_categories(
    evidence_items: list[_PhoneBindingSurfaceEvidence],
    *,
    canonical_surface_count: int,
    competing_challenge_categories: tuple[str, ...],
) -> tuple[str, ...]:
    rejections: list[str] = []
    if len(evidence_items) != 1:
        rejections.append(
            "multiple_phone_binding_surfaces"
            if evidence_items
            else "phone_binding_surface_not_found"
        )
        if canonical_surface_count != 1:
            rejections.append("cross_frame")
        if competing_challenge_categories:
            rejections.append("competing_security_challenge")
        return tuple(dict.fromkeys(rejections))

    evidence = evidence_items[0]
    if (
        canonical_surface_count != 1
        or evidence.surface_type != "page"
        or evidence.surface_identity_category != "page_main_document"
    ):
        rejections.append("cross_frame")
    if (
        evidence.heading_count != 1
        or evidence.canonical_heading_count != 1
    ):
        rejections.append(
            "multiple_heading_candidates"
            if max(evidence.heading_count, evidence.canonical_heading_count) > 1
            else "exact_heading_not_found"
        )
    if (
        evidence.control_count != 1
        or evidence.canonical_control_count != 1
    ):
        rejections.append(
            "multiple_control_candidates"
            if max(evidence.control_count, evidence.canonical_control_count) > 1
            else "exact_control_not_found"
        )
    if evidence.url_category not in {
        "alibaba_account_security",
        "taobao_security",
    }:
        rejections.append("untrusted_url")
    if not evidence.heading_visible:
        rejections.append("heading_not_visible")
    if not evidence.heading_bounding_box_exists:
        rejections.append("heading_not_bounded")
    if not evidence.control_actionable:
        rejections.append("control_not_actionable")
    if not evidence.control_visible:
        rejections.append("control_not_visible")
    if not evidence.control_enabled:
        rejections.append("control_disabled")
    if not evidence.control_bounding_box_exists:
        rejections.append("control_not_bounded")
    if not evidence.node_sets_overlap:
        rejections.append("candidate_node_sets_do_not_overlap")
    if evidence.form_conflict:
        rejections.append("form_conflict")
    if not evidence.same_container and (
        evidence.nearest_common_ancestor_category != "document_root"
    ):
        rejections.append("common_ancestor_not_document_root")
    if (
        evidence.nearest_common_ancestor_category == "document_root"
        and evidence.candidate_root_tag not in {"body", "html"}
    ):
        rejections.append("document_root_tag_mismatch")
    if evidence.control_target_category not in {
        "none",
        "not_categorizable",
        "same_document",
        "alibaba_account_security",
        "taobao_security",
    }:
        rejections.append("untrusted_control_target")
    if competing_challenge_categories:
        rejections.append("competing_security_challenge")
    return tuple(dict.fromkeys(rejections))


def _phone_binding_diagnostics(
    evidence_items: list[_PhoneBindingSurfaceEvidence],
    *,
    raw_surface_count: int,
    canonical_surface_count: int,
    deduplicated_surface_count: int,
    canonicalization_categories: set[str],
    selected_detection_strategy: str,
    competing_challenge_categories: tuple[str, ...],
    page_root_rejection_categories: tuple[str, ...],
) -> dict[str, Any]:
    detected_count = sum(1 for evidence in evidence_items if evidence.detected)
    diagnostics: dict[str, Any] = {
        "phone_binding_candidate_surface_count": len(evidence_items),
        "phone_binding_detected_surface_count": detected_count,
        "phone_binding_raw_surface_count": max(0, int(raw_surface_count)),
        "phone_binding_canonical_surface_count": max(
            0, int(canonical_surface_count)
        ),
        "phone_binding_deduplicated_surface_count": max(
            0, int(deduplicated_surface_count)
        ),
        "phone_binding_surface_canonicalization": (
            "page_main_frame_same_document"
            if "page_main_frame_same_document" in canonicalization_categories
            else "none"
        ),
        "phone_binding_selected_detection_strategy": selected_detection_strategy,
        "phone_binding_competing_challenge_count": len(
            competing_challenge_categories
        ),
        "phone_binding_competing_challenge_category": (
            "none"
            if not competing_challenge_categories
            else competing_challenge_categories[0]
            if len(competing_challenge_categories) == 1
            else "multiple"
        ),
        "phone_binding_competing_challenge_categories": (
            competing_challenge_categories
        ),
        "phone_binding_page_root_rejection_categories": (
            page_root_rejection_categories
        ),
    }
    if len(evidence_items) != 1:
        diagnostics["phone_binding_surface_type"] = (
            "none" if not evidence_items else "multiple"
        )
        return diagnostics
    evidence = evidence_items[0]
    diagnostics.update(
        {
            "phone_binding_surface_type": evidence.surface_type,
            "phone_binding_surface_identity_category": (
                evidence.surface_identity_category
            ),
            "phone_binding_heading_count": evidence.heading_count,
            "phone_binding_control_count": evidence.control_count,
            "phone_binding_heading_tag": evidence.heading_tag,
            "phone_binding_heading_role": evidence.heading_role,
            "phone_binding_heading_type": evidence.heading_type,
            "phone_binding_heading_visible": evidence.heading_visible,
            "phone_binding_heading_bounding_box_exists": (
                evidence.heading_bounding_box_exists
            ),
            "phone_binding_control_tag": evidence.control_tag,
            "phone_binding_control_role": evidence.control_role,
            "phone_binding_control_type": evidence.control_type,
            "phone_binding_control_visible": evidence.control_visible,
            "phone_binding_control_enabled": evidence.control_enabled,
            "phone_binding_control_bounding_box_exists": (
                evidence.control_bounding_box_exists
            ),
            "phone_binding_control_actionable": evidence.control_actionable,
            "phone_binding_control_target_category": (
                evidence.control_target_category
            ),
            "phone_binding_same_container": evidence.same_container,
            "phone_binding_candidate_root_tag": evidence.candidate_root_tag,
            "phone_binding_candidate_root_dom_depth": (
                evidence.candidate_root_dom_depth
            ),
            "phone_binding_nearest_common_ancestor_category": (
                evidence.nearest_common_ancestor_category
            ),
            "phone_binding_same_form": evidence.same_form,
            "phone_binding_form_conflict": evidence.form_conflict,
            "phone_binding_node_sets_overlap": evidence.node_sets_overlap,
            "phone_binding_canonical_heading_count": (
                evidence.canonical_heading_count
            ),
            "phone_binding_canonical_control_count": (
                evidence.canonical_control_count
            ),
            "phone_binding_account_header_hint_category": (
                evidence.account_header_hint_category
            ),
            "phone_binding_url_category": evidence.url_category,
        }
    )
    return diagnostics


async def _classify_email_otp_post_submit_state(
    primary_page: Any,
    inspection: _AuthPageInspection,
) -> tuple[str, str | None, dict[str, Any]]:
    phone_binding_evidence: list[_PhoneBindingSurfaceEvidence] = []
    recognized_challenges: list[tuple[str, str]] = []
    phone_binding_raw_surface_count = 0
    phone_binding_canonical_surface_count = 0
    phone_binding_deduplicated_surface_count = 0
    phone_binding_canonicalization_categories: set[str] = set()
    for page in _live_auth_context_pages(primary_page):
        canonical_surfaces = _canonical_phone_binding_surfaces(page)
        phone_binding_raw_surface_count += canonical_surfaces.raw_surface_count
        phone_binding_canonical_surface_count += len(canonical_surfaces.surfaces)
        phone_binding_deduplicated_surface_count += (
            canonical_surfaces.deduplicated_surface_count
        )
        phone_binding_canonicalization_categories.add(
            canonical_surfaces.canonicalization_category
        )
        for (
            surface_type,
            surface,
            surface_identity_category,
        ) in canonical_surfaces.surfaces:
            compact_body = re.sub(r"\s+", "", await _safe_body_text(surface)).casefold()
            phone_evidence = await _phone_binding_surface_evidence(
                surface_type,
                surface,
                surface_identity_category=surface_identity_category,
                compact_body=compact_body,
            )
            if phone_evidence.heading_count or phone_evidence.control_count:
                phone_binding_evidence.append(phone_evidence)

        for surface_type, surface in _live_auth_page_surfaces(page):
            compact_body = re.sub(r"\s+", "", await _safe_body_text(surface)).casefold()
            captcha_evidence = await _captcha_evidence(surface)
            if any("slider_" in marker for marker in captcha_evidence):
                recognized_challenges.append(("slider", "email_otp_post_submit_slider"))
            elif captcha_evidence:
                recognized_challenges.append(("captcha", "email_otp_post_submit_captcha"))
            parsed = urlparse(str(getattr(surface, "url", "") or ""))
            if (
                (parsed.hostname or "").casefold() == "login.taobao.com"
                and (parsed.path or "").casefold().rstrip("/")
                == "/member/login_unusual.htm"
            ) or any(marker in compact_body for marker in _POST_OTP_UNUSUAL_LOGIN_MARKERS):
                recognized_challenges.append(
                    ("unusual_login", "email_otp_post_submit_unusual_login")
                )
            elif any(marker in compact_body for marker in _POST_OTP_ACCOUNT_SELECTION_MARKERS):
                recognized_challenges.append(
                    ("account_selection", "email_otp_post_submit_account_selection")
                )
            elif any(marker in compact_body for marker in _POST_OTP_CONSENT_MARKERS):
                recognized_challenges.append(("consent", "email_otp_post_submit_consent"))
            elif any(marker in compact_body for marker in _PHONE_CONFIRMATION_MARKERS):
                recognized_challenges.append(
                    ("phone_confirmation", "email_otp_post_submit_phone_confirmation")
                )
            email_text_categories = {
                key
                for key, marker in _EMAIL_CHALLENGE_TEXT_MARKERS
                if marker in compact_body
            }
            if (
                "email_verification" in email_text_categories
                or {"request_code", "six_digit_code"}.issubset(
                    email_text_categories
                )
            ):
                recognized_challenges.append(
                    ("email_otp", "email_otp_post_submit_unknown_state")
                )
            if any(
                marker in compact_body
                for marker in _POST_OTP_SMS_CHALLENGE_MARKERS
            ):
                recognized_challenges.append(
                    ("sms_verification", "email_otp_post_submit_unknown_state")
                )
            if any(
                marker in compact_body
                for marker in _POST_OTP_QR_CHALLENGE_MARKERS
            ):
                recognized_challenges.append(
                    ("qr_login", "email_otp_post_submit_qr_returned")
                )

    detection = inspection.detection
    if (
        detection.status == "email_verification_required"
        or detection.email_challenge_detected
    ):
        recognized_challenges.append(
            ("email_otp", "email_otp_post_submit_unknown_state")
        )
    if detection.status == "waiting_for_phone_confirm":
        recognized_challenges.append(
            ("phone_confirmation", "email_otp_post_submit_phone_confirmation")
        )
    if detection.status == "waiting_for_scan" and (
        detection.reason == "qr_expired" or detection.qr_state_text is not None
    ):
        recognized_challenges.append(
            ("qr_login", "email_otp_post_submit_qr_returned")
        )

    deduplicated_challenges = _deduplicate_recognized_challenges(
        recognized_challenges
    )
    competing_challenge_categories = tuple(
        category for category, _ in deduplicated_challenges
    )
    page_root_rejection_categories = (
        _phone_binding_page_root_rejection_categories(
            phone_binding_evidence,
            canonical_surface_count=phone_binding_canonical_surface_count,
            competing_challenge_categories=competing_challenge_categories,
        )
    )
    selected_detection_strategy = "none"
    if (
        len(phone_binding_evidence) == 1
        and phone_binding_evidence[0].detected
        and not competing_challenge_categories
    ):
        selected_detection_strategy = "unique_trusted_common_container_pair"
    elif (
        len(phone_binding_evidence) == 1
        and not phone_binding_evidence[0].same_container
        and phone_binding_evidence[0].nearest_common_ancestor_category
        == "document_root"
        and not page_root_rejection_categories
    ):
        phone_binding_evidence[0] = replace(
            phone_binding_evidence[0],
            detected=True,
        )
        selected_detection_strategy = "unique_trusted_page_root_pair"

    phone_diagnostics = _phone_binding_diagnostics(
        phone_binding_evidence,
        raw_surface_count=phone_binding_raw_surface_count,
        canonical_surface_count=phone_binding_canonical_surface_count,
        deduplicated_surface_count=phone_binding_deduplicated_surface_count,
        canonicalization_categories=phone_binding_canonicalization_categories,
        selected_detection_strategy=selected_detection_strategy,
        competing_challenge_categories=competing_challenge_categories,
        page_root_rejection_categories=page_root_rejection_categories,
    )
    detected_phone_surfaces = tuple(
        evidence for evidence in phone_binding_evidence if evidence.detected
    )
    if phone_binding_evidence:
        if (
            len(phone_binding_evidence) == 1
            and len(detected_phone_surfaces) == 1
            and not deduplicated_challenges
        ):
            return (
                "phone_binding",
                "email_otp_post_submit_phone_binding_required",
                phone_diagnostics,
            )
        if deduplicated_challenges:
            category, reason = deduplicated_challenges[0]
            return category, reason, phone_diagnostics
        return (
            "phone_binding_ambiguous",
            "email_otp_post_submit_phone_binding_ambiguous",
            phone_diagnostics,
        )
    if deduplicated_challenges:
        category, reason = deduplicated_challenges[0]
        return category, reason, phone_diagnostics

    if detection.status == "waiting_for_phone_confirm":
        return (
            "phone_confirmation",
            "email_otp_post_submit_phone_confirmation",
            phone_diagnostics,
        )
    if detection.status == "waiting_for_scan":
        return "qr_returned", "email_otp_post_submit_qr_returned", phone_diagnostics
    if detection.status == "login_required" and (
        detection.reason == "login_required_ui_visible"
        or _post_otp_url_category(detection.current_url) == "login"
    ):
        return "login_page", "email_otp_post_submit_login_page", phone_diagnostics
    if detection.status in _SECURITY_CHALLENGE_STATUSES:
        return (
            "unsupported_security_challenge",
            "email_otp_post_submit_unknown_state",
            phone_diagnostics,
        )
    return "none", None, phone_diagnostics


async def _retained_phone_binding_reason_override(
    runtime: _AuthBrowserRuntime,
    primary_page: Any,
    inspection: _AuthPageInspection,
) -> str | None:
    retained_reason = runtime.post_otp_reason_code
    if retained_reason not in {
        "email_otp_post_submit_phone_binding_required",
        "email_otp_post_submit_phone_binding_ambiguous",
    }:
        return None
    _, recognized_reason, _ = await _classify_email_otp_post_submit_state(
        primary_page,
        inspection,
    )
    if recognized_reason is not None:
        return recognized_reason
    if inspection.detection.status == "connected":
        return None
    if inspection.detection.reason in {
        "auth_success_hint_only",
        "authenticated_cookie_hint_only",
        "authenticated_navigation_hint_only",
        "authenticated_state_not_found",
    }:
        return retained_reason
    return None


def _log_email_otp_post_submit(
    runtime: _AuthBrowserRuntime,
    *,
    elapsed_seconds: float,
    pages_count: int,
    frames_count: int,
    url_category: str,
    title_category: str,
    navigation_or_page_replacement: bool,
    recognized_challenge_category: str,
    warm_evidence_category: str,
    confirmation_strategy: str,
    final_reason_code: str,
    challenge_diagnostics: dict[str, Any] | None = None,
) -> None:
    _log_auth_event(
        "email_otp_post_submit_reconciliation",
        runtime=runtime,
        elapsed_reconciliation_seconds=round(max(0.0, elapsed_seconds), 3),
        pages_count=max(0, int(pages_count)),
        frames_count=max(0, int(frames_count)),
        url_category=str(url_category),
        page_title_category=str(title_category),
        navigation_or_page_replacement=bool(navigation_or_page_replacement),
        recognized_challenge_category=str(recognized_challenge_category),
        warm_evidence_category=str(warm_evidence_category),
        selected_confirmation_strategy=_safe_confirmation_strategy(confirmation_strategy),
        final_reason_code=(
            _safe_post_otp_reason_code(final_reason_code)
            or "email_otp_post_submit_unknown_state"
        ),
        **dict(challenge_diagnostics or {}),
    )


def _mask_auth_public_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "unknown"
    if len(text) <= 6:
        return f"{text[:2]}..."
    return f"{text[:4]}...{text[-2:]}"


def _log_auth_event(
    event: str,
    *,
    runtime: _AuthBrowserRuntime | None = None,
    session: Any | None = None,
    log_level: int = logging.INFO,
    **fields: Any,
) -> None:
    runtime_public_id = getattr(runtime, "auth_public_id", "unknown")
    auth_public_id = (
        runtime_public_id
        if runtime_public_id != "unknown"
        else _mask_auth_public_id(getattr(session, "public_id", None))
    )
    payload: dict[str, Any] = {
        "event": str(event),
        "auth_public_id": auth_public_id,
        "auth_session_ref": auth_public_id,
    }
    payload.update(
        {
            str(key): _safe_log_value(str(key), value)
            for key, value in fields.items()
        }
    )
    _auth_event_logger.log(
        log_level,
        "user_1688_auth_event %s",
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
    )


def log_automatic_warm_relaunch_suppressed(
    session: Any,
    status: AuthBrowserStatusView,
) -> None:
    _log_auth_event(
        "automatic_warm_relaunch_suppressed",
        session=session,
        runtime_status=status.status,
        suppression_reason=(
            status.login_detection_reason or "inactive_cold_verification_result"
        ),
    )


async def _log_auth_inspection(
    runtime: _AuthBrowserRuntime,
    event: str,
    inspection: _AuthPageInspection,
    **fields: Any,
) -> None:
    detection = inspection.detection
    url_metadata = _safe_auth_url_metadata(detection.current_url)
    page_title = detection.page_title or await _safe_page_title(inspection.page)
    _log_auth_event(
        event,
        runtime=runtime,
        host_category=(
            detection.url_host_category
            if detection.url_host_category != "unknown"
            else url_metadata["host_category"]
        ),
        path_category=(
            detection.url_path_category
            if detection.url_path_category != "unknown"
            else url_metadata["path_category"]
        ),
        title_category=(
            detection.title_category
            if detection.title_category != "none"
            else _safe_title_category(page_title)
        ),
        query_present=detection.url_query_present,
        security_token_redacted=detection.url_security_token_redacted,
        workspace_path_rule_category=detection.workspace_path_rule_category,
        workspace_path_normalization_category=(
            detection.workspace_path_normalization_category
        ),
        query_category=detection.workspace_query_category,
        query_parameter_count=detection.workspace_query_parameter_count,
        query_value_length_bucket=(
            detection.workspace_query_value_length_bucket
        ),
        query_value_character_class_category=(
            detection.workspace_query_value_character_class_category
        ),
        selected_evidence_strategy=detection.reason,
        detected_auth_state=detection.status,
        detected_qr_state=detection.qr_state_text,
        phone_confirmation_markers_found=(
            (detection.qr_state_text,)
            if detection.phone_confirmation_pending and detection.qr_state_text
            else ()
        ),
        strong_positive_markers=(
            detection.positive_evidence or (detection.reason,)
            if detection.status == "connected"
            else ()
        ),
        negative_markers=(
            () if detection.status == "connected" else (detection.reason,)
        ),
        security_challenge_detected=detection.security_challenge_detected,
        email_challenge_detected=detection.email_challenge_detected,
        security_challenge_evidence=(
            detection.challenge_evidence
            if detection.security_challenge_detected
            else ()
        ),
        email_challenge_evidence=(
            detection.challenge_evidence
            if detection.email_challenge_detected
            else ()
        ),
        surface_classifications=tuple(
            {
                "surface_type": surface.surface_type,
                "host_category": surface.host_category,
                "path_category": surface.path_category,
                "title_category": surface.title_category,
                "query_present": surface.query_present,
                "security_token_redacted": surface.security_token_redacted,
                "classification": surface.classification,
                "decision": surface.decision,
                "matched_markers": surface.matched_markers,
                "inspection_attempt": surface.inspection_attempt,
                "elapsed_time_bucket": surface.elapsed_time_bucket,
                "document_ready_state": (
                    surface.rendering.document_ready_state
                ),
                "body_present": surface.rendering.body_present,
                "body_child_count_bucket": (
                    surface.rendering.body_child_count_bucket
                ),
                "visible_body_text_length_bucket": (
                    surface.rendering.visible_body_text_length_bucket
                ),
                "document_height_bucket": (
                    surface.rendering.document_height_bucket
                ),
                "visible_content_region": (
                    surface.rendering.visible_content_region
                ),
                "buyer_workspace_title_heading_marker_count": (
                    surface.rendering.buyer_workspace_title_heading_marker_count
                ),
                "authenticated_account_avatar_marker_count": (
                    surface.rendering.authenticated_account_avatar_marker_count
                ),
                "authenticated_navigation_marker_count": (
                    surface.rendering.authenticated_navigation_marker_count
                ),
                "order_dashboard_marker_count": (
                    surface.rendering.order_dashboard_marker_count
                ),
                "login_challenge_marker_categories": (
                    surface.rendering.login_challenge_marker_categories
                ),
                "page_or_frame_replacement_observed": (
                    surface.page_or_frame_replacement_observed
                ),
                "selected_final_reason": surface.selected_final_reason,
                "selected_evidence_strategy": surface.decision,
            }
            for surface in inspection.surface_classifications
        ),
        warm_status=detection.status,
        warm_reason=detection.reason,
        pages_count=inspection.pages_count,
        **fields,
    )


def _log_auth_shutdown(
    runtime: _AuthBrowserRuntime,
    event: str,
    result: BrowserContextShutdownResult,
) -> None:
    _log_auth_event(
        event,
        runtime=runtime,
        success=result.success,
        context_closed=result.context_closed,
        playwright_stopped=result.playwright_stopped,
        context_close_error_type=(
            type(result.context_close_error).__name__
            if result.context_close_error is not None
            else None
        ),
        playwright_stop_error_type=(
            type(result.playwright_stop_error).__name__
            if result.playwright_stop_error is not None
            else None
        ),
    )


def _runtime_is_active(runtime: _AuthBrowserRuntime) -> bool:
    return bool(runtime.task is not None and not runtime.task.done() and not runtime.stopping)


def _email_code_cooldown_remaining(
    runtime: _AuthBrowserRuntime,
    *,
    now: datetime,
) -> int:
    requested_at = _as_utc(runtime.email_code_requested_at)
    if requested_at is None:
        return 0
    remaining = (
        requested_at
        + timedelta(seconds=_EMAIL_CODE_REQUEST_COOLDOWN_SECONDS)
        - (_as_utc(now) or _utc_now())
    ).total_seconds()
    return max(0, int(remaining + 0.999))


def _telegram_user_id_for_profile_dir(profile_dir: Path) -> int:
    name = profile_dir.name
    if not name.startswith("client_"):
        raise ValueError("auth profile directory is not a per-user commercial profile")
    try:
        telegram_user_id = int(name.removeprefix("client_"))
    except ValueError as exc:
        raise ValueError("auth profile directory has an invalid user id") from exc
    if telegram_user_id <= 0:
        raise ValueError("auth profile directory has an invalid user id")
    expected = Path(resolve_user_1688_profile_dir(telegram_user_id)).expanduser().resolve(strict=False)
    if profile_dir != expected:
        raise ValueError("auth profile directory is outside the configured per-user profile root")
    return telegram_user_id


def _cold_workspace_response_status_category(response: Any) -> str:
    if response is None:
        return "response_unavailable"
    try:
        status = int(getattr(response, "status", 0) or 0)
    except (TypeError, ValueError):
        return "response_unavailable"
    if status == 404:
        return "http_404"
    if 200 <= status < 300:
        return "http_success"
    if 300 <= status < 400:
        return "http_redirect"
    if 400 <= status < 500:
        return "http_client_error"
    if status >= 500:
        return "http_server_error"
    return "response_unavailable"


def _cold_workspace_redirect_category(target_url: str, final_url: Any) -> str:
    parsed_target = urlparse(str(target_url or ""))
    parsed_final = urlparse(str(final_url or ""))
    final_metadata = _safe_auth_url_metadata(final_url)
    if final_metadata["host_category"] == "about_blank":
        return "about_blank"
    if (parsed_final.hostname or "").casefold() != (parsed_target.hostname or "").casefold():
        return "host_changed"
    final_path_category = _cold_workspace_path_category(final_url)
    if final_path_category == "workspace_error":
        return "workspace_error"
    if final_path_category != "buyer_workspace":
        return "workspace_path_changed"
    final_target, _ = _validated_cold_workspace_target(final_url)
    if final_target is not None and final_target.url == target_url:
        return "same_workspace_entry"
    if (parsed_final.path or "/").casefold() == (parsed_target.path or "/").casefold():
        return "workspace_query_changed"
    return "workspace_path_changed"


def _cold_workspace_pending_inspection(
    page: Any,
    *,
    reason: str,
) -> _AuthPageInspection:
    raw_current_url = str(getattr(page, "url", "") or "")
    metadata = _safe_auth_url_metadata(raw_current_url)
    detection = AuthPageDetection(
        status="workspace_verification_pending",
        current_url=_sanitize_auth_url(raw_current_url),
        qr_scanned=False,
        phone_confirmation_pending=False,
        reason=reason,
        url_host_category=metadata["host_category"],
        url_path_category=_cold_workspace_path_category(raw_current_url),
        url_query_present=metadata["query_present"],
        url_security_token_redacted=metadata["security_token_redacted"],
        workspace_path_rule_category=metadata["workspace_path_rule_category"],
        workspace_path_normalization_category=metadata[
            "workspace_path_normalization_category"
        ],
        workspace_query_category=metadata["workspace_query_category"],
        workspace_query_parameter_count=metadata[
            "workspace_query_parameter_count"
        ],
        workspace_query_value_length_bucket=metadata[
            "workspace_query_value_length_bucket"
        ],
        workspace_query_value_character_class_category=metadata[
            "workspace_query_value_character_class_category"
        ],
    )
    return _AuthPageInspection(
        page=page,
        detection=detection,
        screenshot_png=None,
        qr_expired=False,
        pages_count=max(1, len(_live_auth_context_pages(page))),
    )


async def _prepare_cold_workspace_entry(
    runtime: _AuthBrowserRuntime,
    page: Any,
    target: _ColdWorkspaceTarget,
) -> _ColdWorkspaceEntryResult:
    initial_url = str(getattr(page, "url", "") or "")
    initial_metadata = _safe_auth_url_metadata(initial_url)
    if initial_metadata["host_category"] == "about_blank":
        _log_auth_event(
            "cold_workspace_about_blank_detected",
            runtime=runtime,
            host_category="about_blank",
            path_category="blank",
            query_present=False,
            allowlisted_query_key_categories=(),
            status_category="initial_page",
        )

    initial_target, _ = _validated_cold_workspace_target(initial_url)
    if initial_target is not None and initial_target.url == target.url:
        _log_auth_event(
            "cold_workspace_navigation_suppressed",
            runtime=runtime,
            host_category=target.host_category,
            path_category=target.path_category,
            query_present=target.query_present,
            allowlisted_query_key_categories=target.allowlisted_query_key_categories,
            query_parameter_count=target.query_parameter_count,
            query_value_length_bucket=target.query_value_length_bucket,
            query_value_character_class_category=(
                target.query_value_character_class_category
            ),
            status_category="already_at_validated_target",
            workspace_path_rule_category=target.workspace_path_rule_category,
            workspace_path_normalization_category=(
                target.workspace_path_normalization_category
            ),
        )
        response_status_category = "not_requested"
        redirect_category = "same_workspace_entry"
    else:
        _log_auth_event(
            "cold_workspace_initial_navigation_started",
            runtime=runtime,
            host_category=target.host_category,
            path_category=target.path_category,
            query_present=target.query_present,
            allowlisted_query_key_categories=target.allowlisted_query_key_categories,
            query_parameter_count=target.query_parameter_count,
            query_value_length_bucket=target.query_value_length_bucket,
            query_value_character_class_category=(
                target.query_value_character_class_category
            ),
            status_category="navigation_started",
            workspace_path_rule_category=target.workspace_path_rule_category,
            workspace_path_normalization_category=(
                target.workspace_path_normalization_category
            ),
        )
        response = None
        navigation_error_category: str | None = None
        try:
            response = await page.goto(
                target.url,
                wait_until="domcontentloaded",
                timeout=45_000,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            is_timeout = (
                "timeout" in exc.__class__.__name__.casefold()
                or "timeout" in str(exc).casefold()
            )
            navigation_error_category = (
                "navigation_timeout" if is_timeout else "navigation_error"
            )
        final_url = str(getattr(page, "url", "") or "")
        response_status_category = (
            navigation_error_category
            or _cold_workspace_response_status_category(response)
        )
        redirect_category = _cold_workspace_redirect_category(target.url, final_url)
        completed_metadata = _safe_auth_url_metadata(final_url)
        _log_auth_event(
            "cold_workspace_initial_navigation_completed",
            runtime=runtime,
            host_category=completed_metadata["host_category"],
            path_category=_cold_workspace_path_category(final_url),
            query_present=completed_metadata["query_present"],
            allowlisted_query_key_categories=target.allowlisted_query_key_categories,
            query_parameter_count=target.query_parameter_count,
            query_value_length_bucket=target.query_value_length_bucket,
            query_value_character_class_category=(
                target.query_value_character_class_category
            ),
            response_status_category=response_status_category,
            redirect_category=redirect_category,
            workspace_path_rule_category=completed_metadata[
                "workspace_path_rule_category"
            ],
            workspace_path_normalization_category=completed_metadata[
                "workspace_path_normalization_category"
            ],
        )
        if navigation_error_category == "navigation_error":
            return _ColdWorkspaceEntryResult(
                pending_reason="cold_workspace_navigation_failed",
                response_status_category=response_status_category,
                redirect_category=redirect_category,
            )

    final_url = str(getattr(page, "url", "") or "")
    final_metadata = _safe_auth_url_metadata(final_url)
    final_path_category = _cold_workspace_path_category(final_url)
    if final_metadata["host_category"] == "about_blank":
        _log_auth_event(
            "cold_workspace_about_blank_detected",
            runtime=runtime,
            host_category="about_blank",
            path_category="blank",
            query_present=False,
            allowlisted_query_key_categories=(),
            status_category="after_initial_navigation",
        )
        return _ColdWorkspaceEntryResult(
            pending_reason="cold_workspace_about_blank_detected",
            response_status_category=response_status_category,
            redirect_category=redirect_category,
        )
    if (
        response_status_category
        in {"http_404", "http_client_error", "http_server_error"}
        or (
            final_metadata["host_category"] == "work_1688"
            and final_path_category in {"workspace_error", "unapproved_workspace_route"}
        )
    ):
        _log_auth_event(
            "cold_workspace_entry_invalid",
            runtime=runtime,
            host_category=final_metadata["host_category"],
            path_category=final_path_category,
            query_present=final_metadata["query_present"],
            allowlisted_query_key_categories=target.allowlisted_query_key_categories,
            query_parameter_count=target.query_parameter_count,
            query_value_length_bucket=target.query_value_length_bucket,
            query_value_character_class_category=(
                target.query_value_character_class_category
            ),
            response_status_category=response_status_category,
            redirect_category=redirect_category,
            workspace_path_rule_category=final_metadata[
                "workspace_path_rule_category"
            ],
            workspace_path_normalization_category=final_metadata[
                "workspace_path_normalization_category"
            ],
        )
        return _ColdWorkspaceEntryResult(
            pending_reason="cold_workspace_entry_invalid",
            response_status_category=response_status_category,
            redirect_category=redirect_category,
        )
    return _ColdWorkspaceEntryResult(
        response_status_category=response_status_category,
        redirect_category=redirect_category,
    )


async def _navigate_to_login(page: Any, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as exc:
        if "timeout" not in exc.__class__.__name__.casefold() and "timeout" not in str(exc).casefold():
            raise


async def _navigate_to_initial_login(
    page: Any,
    url: str,
) -> _InitialLoginNavigationResult:
    started_at = asyncio.get_running_loop().time()
    previous_state = _initial_login_page_state_from_url(page)
    for attempt in (1, 2):
        _log_initial_login_navigation_event(
            "initial_login_navigation_started",
            attempt=attempt,
            error_category="none",
            state=previous_state,
            retry=attempt > 1,
            elapsed_seconds=asyncio.get_running_loop().time() - started_at,
        )
        try:
            await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=_INITIAL_LOGIN_NAVIGATION_TIMEOUT_MS,
            )
        except Exception as exc:
            error_category = _initial_login_navigation_error_category(exc)
            state = await _safe_initial_login_page_state(page)
            elapsed_seconds = asyncio.get_running_loop().time() - started_at
            if error_category is None:
                _log_initial_login_navigation_event(
                    "initial_login_navigation_retry_suppressed",
                    attempt=attempt,
                    error_category="non_transient_navigation_error",
                    state=state,
                    retry=False,
                    elapsed_seconds=elapsed_seconds,
                )
                return _InitialLoginNavigationResult(
                    terminal_failure_reason=(
                        "initial_login_navigation_non_transient_failure"
                    )
                )

            retry_available = attempt == 1 and state.retry_allowed
            _log_initial_login_navigation_event(
                "initial_login_navigation_transient_failure",
                attempt=attempt,
                error_category=error_category,
                state=state,
                retry=retry_available,
                elapsed_seconds=elapsed_seconds,
            )
            if state.suppress_retry:
                _log_initial_login_navigation_event(
                    "initial_login_navigation_retry_suppressed",
                    attempt=attempt,
                    error_category=error_category,
                    state=state,
                    retry=False,
                    elapsed_seconds=elapsed_seconds,
                )
                _log_initial_login_navigation_event(
                    "initial_login_navigation_recovered",
                    attempt=attempt,
                    error_category=error_category,
                    state=state,
                    retry=False,
                    elapsed_seconds=elapsed_seconds,
                )
                return _InitialLoginNavigationResult(
                    preserve_page_state=state.preserve_page_state,
                )
            if not retry_available:
                if attempt == 1:
                    _log_initial_login_navigation_event(
                        "initial_login_navigation_retry_suppressed",
                        attempt=attempt,
                        error_category=error_category,
                        state=state,
                        retry=False,
                        elapsed_seconds=elapsed_seconds,
                    )
                _log_initial_login_navigation_event(
                    "initial_login_navigation_exhausted",
                    attempt=attempt,
                    error_category=error_category,
                    state=state,
                    retry=False,
                    elapsed_seconds=elapsed_seconds,
                )
                return _InitialLoginNavigationResult(
                    terminal_failure_reason=(
                        "initial_login_navigation_transient_failure"
                    )
                )

            _log_initial_login_navigation_event(
                "initial_login_navigation_retry_scheduled",
                attempt=attempt,
                error_category=error_category,
                state=state,
                retry=True,
                elapsed_seconds=elapsed_seconds,
            )
            await asyncio.sleep(_INITIAL_LOGIN_NAVIGATION_RETRY_BACKOFF_SECONDS)
            previous_state = state
            continue

        state = await _safe_initial_login_page_state(page)
        if attempt > 1:
            _log_initial_login_navigation_event(
                "initial_login_navigation_recovered",
                attempt=attempt,
                error_category="none",
                state=state,
                retry=False,
                elapsed_seconds=asyncio.get_running_loop().time() - started_at,
            )
            return _InitialLoginNavigationResult(
                preserve_page_state=state.preserve_page_state,
            )
        return _InitialLoginNavigationResult(
            preserve_page_state=state.preserve_page_state,
        )

    return _InitialLoginNavigationResult(
        terminal_failure_reason="initial_login_navigation_transient_failure"
    )


def _initial_login_navigation_error_category(exc: Exception) -> str | None:
    name = exc.__class__.__name__.casefold()
    message = str(exc).casefold()
    categories = (
        ("net_timeout", ("err_timed_out", "err_dns_timed_out")),
        ("connection_reset", ("err_connection_reset",)),
        ("connection_closed", ("err_connection_closed",)),
        ("network_changed", ("err_network_changed",)),
        (
            "temporary_dns_failure",
            (
                "err_name_not_resolved",
                "eai_again",
                "temporary failure in name resolution",
            ),
        ),
    )
    for category, markers in categories:
        if any(marker in message for marker in markers):
            return category
    if "timeouterror" in name or (
        "timeout" in message and "exceeded" in message
    ):
        return "navigation_timeout"
    return None


async def _safe_initial_login_page_state(page: Any) -> _InitialLoginPageState:
    try:
        inspection = await _inspect_auth_context_pages_once(
            page,
            auth_flow_started=True,
            qr_scanned_seen=False,
            capture_screenshot=False,
        )
    except Exception:
        return _initial_login_page_state_from_url(page)
    return _initial_login_page_state_from_detection(inspection.detection)


def _initial_login_page_state_from_url(page: Any) -> _InitialLoginPageState:
    raw_url = str(getattr(page, "url", "") or "")
    metadata = _safe_auth_url_metadata(raw_url)
    scheme = urlparse(raw_url).scheme.casefold()
    browser_error = scheme == "chrome-error"
    retry_allowed = bool(
        metadata["host_category"] in {"about_blank", "blank_or_relative"}
        or browser_error
    )
    return _InitialLoginPageState(
        category=(
            "browser_error_surface"
            if browser_error
            else "about_blank"
            if metadata["host_category"] == "about_blank"
            else "unresolved_incomplete_navigation"
            if retry_allowed
            else "unsafe_or_unknown"
        ),
        host_category=metadata["host_category"],
        path_category=metadata["path_category"],
        suppress_retry=False,
        retry_allowed=retry_allowed,
    )


def _initial_login_page_state_from_detection(
    detection: AuthPageDetection,
) -> _InitialLoginPageState:
    host_category = detection.url_host_category
    path_category = detection.url_path_category
    scheme = urlparse(detection.current_url).scheme.casefold()
    if detection.status in _SECURITY_CHALLENGE_STATUSES:
        return _InitialLoginPageState(
            "challenge_surface",
            host_category,
            path_category,
            suppress_retry=True,
            retry_allowed=False,
            preserve_page_state=True,
        )
    if detection.status == "connected":
        return _InitialLoginPageState(
            "authenticated_surface",
            host_category,
            path_category,
            suppress_retry=True,
            retry_allowed=False,
            preserve_page_state=True,
        )
    if _work_1688_workspace_shell_is_unconfirmed(detection):
        return _InitialLoginPageState(
            "buyer_workspace_shell",
            host_category,
            path_category,
            suppress_retry=True,
            retry_allowed=False,
            preserve_page_state=True,
        )
    strong_login_surface = bool(
        detection.reason
        in {
            "qr_expired",
            "qr_scanned_waiting_phone_confirmation",
            "login_required_ui_visible",
        }
        or (
            detection.reason == "login_form_visible"
            and scheme == "https"
            and host_category in {"login_1688", "login_taobao"}
            and detection.rendering.visible_content_region != "blank"
        )
    )
    if strong_login_surface:
        return _InitialLoginPageState(
            "login_or_qr_surface",
            host_category,
            path_category,
            suppress_retry=True,
            retry_allowed=False,
        )

    browser_error = scheme == "chrome-error"
    approved_incomplete_navigation = bool(
        scheme == "https"
        and host_category
        in {
            "login_1688",
            "login_taobao",
            "work_1688",
            "taobao_security",
            "alibaba_security",
        }
    )
    retry_allowed = bool(
        host_category in {"about_blank", "blank_or_relative"}
        or browser_error
        or approved_incomplete_navigation
    )
    return _InitialLoginPageState(
        category=(
            "browser_error_surface"
            if browser_error
            else "about_blank"
            if host_category == "about_blank"
            else "unresolved_incomplete_navigation"
            if retry_allowed
            else "unsafe_or_unknown"
        ),
        host_category=host_category,
        path_category=path_category,
        suppress_retry=False,
        retry_allowed=retry_allowed,
    )


def _log_initial_login_navigation_event(
    event: str,
    *,
    attempt: int,
    error_category: str,
    state: _InitialLoginPageState,
    retry: bool,
    elapsed_seconds: float,
) -> None:
    payload = {
        "event": str(event),
        "attempt": max(1, min(2, int(attempt))),
        "error_category": str(error_category),
        "host_category": state.host_category,
        "path_category": state.path_category,
        "page_state_category": state.category,
        "retry": bool(retry),
        "elapsed_time_bucket": _workspace_elapsed_time_bucket(
            max(0.0, float(elapsed_seconds))
        ),
    }
    _auth_event_logger.info(
        "user_1688_auth_event %s",
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
    )


def _auth_page_is_live(page: Any) -> bool:
    if page is None:
        return False
    is_closed = getattr(page, "is_closed", None)
    if callable(is_closed):
        try:
            return not bool(is_closed())
        except Exception:
            return False
    return True


async def _navigate_to_fresh_qr_login(page: Any, url: str) -> None:
    if not _auth_page_is_live(page):
        raise AuthBrowserQrRefreshError("fresh_qr_runtime_not_active")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise AuthBrowserQrRefreshError(
            "fresh_qr_navigation_failed",
            recoverable=True,
        ) from exc
    if not _auth_page_is_live(page):
        raise AuthBrowserQrRefreshError("fresh_qr_runtime_changed")


async def _show_qr_login(page: Any) -> None:
    for marker in ("\u626b\u7801\u767b\u5f55", "\u4f7f\u7528 1688 / \u6dd8\u5b9dApp \u626b\u7801\u767b\u5f55"):
        try:
            locator = page.get_by_text(marker, exact=False).first
            if await locator.is_visible(timeout=1_500):
                await locator.click(timeout=2_000)
                return
        except Exception:
            continue


async def _click_qr_refresh(page: Any) -> bool:
    for marker in reversed(_QR_EXPIRED_MARKERS):
        try:
            locator = page.get_by_text(marker, exact=False).first
            if await locator.is_visible(timeout=1_500):
                await locator.click(timeout=3_000)
                return True
        except Exception:
            continue
    return False


async def _reload_or_navigate_login(page: Any) -> str:
    reload_page = getattr(page, "reload", None)
    if callable(reload_page):
        try:
            await reload_page(wait_until="domcontentloaded", timeout=45_000)
            await _show_qr_login(page)
            return "qr_refresh_fallback_reload"
        except Exception:
            logger.debug("user_1688_auth_qr_reload_fallback_failed", exc_info=True)
    await _navigate_to_login(page, _auth_login_url())
    await _show_qr_login(page)
    return "qr_refresh_fallback_navigation"


async def _reload_workspace_page_once(page: Any) -> None:
    if not _auth_page_is_live(page):
        raise RuntimeError("workspace recovery page is not active")
    reload_page = getattr(page, "reload", None)
    if not callable(reload_page):
        raise RuntimeError("workspace recovery reload is unavailable")
    await reload_page(
        wait_until="domcontentloaded",
        timeout=_INITIAL_LOGIN_NAVIGATION_TIMEOUT_MS,
    )
    if not _auth_page_is_live(page):
        raise RuntimeError("workspace recovery page changed during reload")


async def _capture_screenshot(page: Any) -> bytes | None:
    try:
        screenshot = await page.screenshot(type="png", full_page=False)
    except Exception:
        return None
    return bytes(screenshot) if screenshot else None


async def _safe_body_text(page: Any) -> str:
    try:
        return str(await page.locator("body").inner_text(timeout=3_000) or "")
    except Exception:
        return ""


async def _challenge_dom_evidence(page: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    async def visible_evidence(
        selectors: tuple[tuple[str, str], ...],
    ) -> tuple[str, ...]:
        found: list[str] = []
        for key, selector in selectors:
            try:
                locator = page.locator(selector)
                first = getattr(locator, "first", locator)
                if await first.is_visible(timeout=500):
                    found.append(f"dom_{key}")
            except Exception:
                continue
        return tuple(found)

    return (
        await visible_evidence(_SECURITY_CHALLENGE_DOM_SELECTORS),
        await visible_evidence(_EMAIL_CHALLENGE_DOM_SELECTORS),
    )


def _extract_visible_masked_email(value: Any) -> str | None:
    match = _MASKED_EMAIL_PATTERN.search(str(value or ""))
    if match is None:
        return None
    candidate = re.sub(r"\s+", "", match.group(0))[:160]
    if "*" not in candidate or _EMAIL_VALUE_PATTERN.fullmatch(candidate):
        return None
    return candidate


def _mask_sensitive_text(value: Any) -> str:
    text = str(value or "")
    text = _HTTP_URL_PATTERN.sub(
        lambda match: _inline_safe_url_label(match.group(0)),
        text,
    )
    text = _MASKED_EMAIL_PATTERN.sub("[email-redacted]", text)
    text = _EMAIL_VALUE_PATTERN.sub("[email-redacted]", text)
    text = _SIX_DIGIT_VALUE_PATTERN.sub("[otp-redacted]", text)
    return _SECRET_ASSIGNMENT_PATTERN.sub(lambda match: f"{match.group(1)}=[redacted]", text)


def _workspace_path_normalization_category(changes: set[str]) -> str:
    if not changes:
        return "unchanged"
    if len(changes) == 1:
        return next(iter(changes))
    return "combined_safe_normalization"


def _work_1688_buyer_workspace_path_rule(value: Any) -> _WorkspacePathRule:
    raw_path = str(value or "/")
    if not raw_path.startswith("/") or "\x00" in raw_path:
        return _WorkspacePathRule(
            canonical_path=None,
            rule_category="unapproved_workspace_route",
            normalization_category="rejected_invalid_path_syntax",
        )
    if _INVALID_PERCENT_ESCAPE_PATTERN.search(raw_path):
        return _WorkspacePathRule(
            canonical_path=None,
            rule_category="unapproved_workspace_route",
            normalization_category="rejected_malformed_percent_encoding",
        )
    if _ENCODED_PATH_SEPARATOR_PATTERN.search(raw_path):
        return _WorkspacePathRule(
            canonical_path=None,
            rule_category="unapproved_workspace_route",
            normalization_category="rejected_encoded_separator",
        )

    changes: set[str] = set()
    try:
        decoded_path = unquote_to_bytes(raw_path).decode("ascii")
    except UnicodeDecodeError:
        return _WorkspacePathRule(
            canonical_path=None,
            rule_category="unapproved_workspace_route",
            normalization_category="rejected_non_static_encoding",
        )
    if "%" in raw_path:
        changes.add("percent_decoded_static")
    if "\\" in decoded_path or any(
        segment in {".", ".."} for segment in decoded_path.split("/")
    ):
        return _WorkspacePathRule(
            canonical_path=None,
            rule_category="unapproved_workspace_route",
            normalization_category="rejected_dynamic_path_syntax",
        )

    collapsed_path = re.sub(r"/{2,}", "/", decoded_path)
    if collapsed_path != decoded_path:
        changes.add("repeated_slash_normalized")
    casefolded_path = collapsed_path.casefold()
    if casefolded_path != collapsed_path:
        changes.add("case_normalized")
    canonical_path = casefolded_path
    if len(canonical_path) > 1 and canonical_path.endswith("/"):
        canonical_path = canonical_path.rstrip("/")
        changes.add("trailing_slash_normalized")

    normalization_category = _workspace_path_normalization_category(changes)
    route_family = _WORK_1688_BUYER_WORKSPACE_ROUTE_FAMILIES.get(canonical_path)
    if route_family is not None:
        return _WorkspacePathRule(
            canonical_path=canonical_path,
            rule_category=route_family,
            normalization_category=normalization_category,
            accepted=True,
        )
    if canonical_path.startswith("/error/") or canonical_path.endswith("/404.htm"):
        return _WorkspacePathRule(
            canonical_path=canonical_path,
            rule_category="workspace_error",
            normalization_category=normalization_category,
            workspace_error=True,
        )
    return _WorkspacePathRule(
        canonical_path=canonical_path,
        rule_category="unapproved_workspace_route",
        normalization_category=normalization_category,
    )


def _workspace_query_value_length_bucket(value: str) -> str:
    length = len(value)
    if length == 0:
        return "empty"
    if length <= 24:
        return "1_to_24"
    if length <= 64:
        return "25_to_64"
    if length <= 192:
        return "65_to_192"
    return "over_192"


def _work_1688_buyer_workspace_route_rule(value: Any) -> _WorkspaceRouteRule:
    """Validate one complete Buyer Workspace URL without exposing its query value."""

    raw_url = str(value or "").strip()
    parsed = urlparse(raw_url)
    path_rule = _work_1688_buyer_workspace_path_rule(parsed.path or "/")

    def rejected(
        rejection_category: str,
        *,
        workspace_error: bool = False,
        query_parameter_count: int = 0,
    ) -> _WorkspaceRouteRule:
        return _WorkspaceRouteRule(
            canonical_path=path_rule.canonical_path,
            rule_category=(
                "workspace_error" if workspace_error else "unapproved_workspace_route"
            ),
            normalization_category=path_rule.normalization_category,
            workspace_error=workspace_error,
            query_parameter_count=max(0, int(query_parameter_count)),
            rejection_category=rejection_category,
        )

    try:
        port = parsed.port
    except ValueError:
        return rejected("rejected_invalid_port")
    if parsed.scheme.casefold() != "https":
        return rejected("rejected_non_https")
    if (parsed.hostname or "").casefold() != "work.1688.com":
        return rejected("rejected_unapproved_host")
    if port not in {None, 443} or parsed.username is not None or parsed.password is not None:
        return rejected("rejected_credentials_or_port")
    if path_rule.workspace_error:
        return rejected("rejected_unapproved_path", workspace_error=True)
    if not path_rule.accepted or path_rule.canonical_path is None:
        return rejected("rejected_unapproved_path")
    if parsed.params or parsed.fragment:
        return rejected("rejected_fragment_or_params")

    try:
        query_pairs = parse_qsl(
            parsed.query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=4,
        )
    except (ValueError, TypeError):
        return rejected("rejected_malformed_query")
    if parsed.query and not query_pairs:
        return rejected("rejected_malformed_query")

    query_parameter_count = len(query_pairs)
    normalized_keys = [str(raw_key or "").casefold() for raw_key, _ in query_pairs]
    if any(
        sensitive_part in key
        for key in normalized_keys
        for sensitive_part in _SENSITIVE_URL_KEY_PARTS
    ):
        return rejected(
            "rejected_sensitive_query",
            query_parameter_count=query_parameter_count,
        )
    if len(set(normalized_keys)) != len(normalized_keys):
        return rejected(
            "rejected_duplicate_query",
            query_parameter_count=query_parameter_count,
        )

    if path_rule.rule_category == "buyer_workspace_root_trace":
        if query_parameter_count == 0:
            return rejected("rejected_required_query")
        if query_parameter_count != 1:
            return rejected(
                "rejected_unexpected_query_count",
                query_parameter_count=query_parameter_count,
            )
        raw_key, raw_value = query_pairs[0]
        key = str(raw_key or "")
        value_text = str(raw_value or "")
        if key != _WORKSPACE_ROOT_TRACE_QUERY_KEY:
            return rejected(
                "rejected_unknown_query",
                query_parameter_count=query_parameter_count,
            )
        if "%" in parsed.query:
            return rejected(
                "rejected_encoded_query",
                query_parameter_count=query_parameter_count,
            )
        if value_text == _WORKSPACE_ROOT_BLANK_LOGIN_TRACE_VALUE:
            validated_query = urlencode([(key, value_text)], doseq=True)
            return _WorkspaceRouteRule(
                canonical_path=path_rule.canonical_path,
                rule_category=_WORKSPACE_ROOT_BLANK_LOGIN_TRACE_RULE_CATEGORY,
                normalization_category=path_rule.normalization_category,
                accepted=True,
                validated_query=validated_query,
                allowlisted_query_key_categories=(
                    _WORKSPACE_ROOT_BLANK_LOGIN_TRACE_QUERY_CATEGORY,
                ),
                query_parameter_count=1,
                query_value_length_bucket=_workspace_query_value_length_bucket(
                    value_text
                ),
                query_value_character_class_category="static_ascii_server_marker",
                rejection_category="accepted",
            )
        if not _WORKSPACE_ROOT_TRACE_VALUE_PATTERN.fullmatch(value_text):
            return rejected(
                "rejected_sensitive_query_value",
                query_parameter_count=query_parameter_count,
            )
        validated_query = urlencode([(key, value_text)], doseq=True)
        return _WorkspaceRouteRule(
            canonical_path=path_rule.canonical_path,
            rule_category=path_rule.rule_category,
            normalization_category=path_rule.normalization_category,
            accepted=True,
            validated_query=validated_query,
            allowlisted_query_key_categories=(
                _WORKSPACE_ROOT_TRACE_QUERY_CATEGORY,
            ),
            query_parameter_count=1,
            query_value_length_bucket=_workspace_query_value_length_bucket(
                value_text
            ),
            query_value_character_class_category="ascii_alphanumeric",
            rejection_category="accepted",
        )

    normalized_pairs: list[tuple[str, str]] = []
    query_key_categories: list[str] = []
    for (raw_key, raw_value), key in zip(query_pairs, normalized_keys):
        value_text = str(raw_value or "")
        key_category = _WORKSPACE_QUERY_KEY_CATEGORIES.get(key)
        if key_category is None:
            return rejected(
                "rejected_unknown_query",
                query_parameter_count=query_parameter_count,
            )
        if (
            not _WORKSPACE_QUERY_VALUE_PATTERN.fullmatch(value_text)
            or value_text.isdigit()
            or _HTTP_URL_PATTERN.search(value_text)
            or _EMAIL_VALUE_PATTERN.search(value_text)
            or _SECRET_ASSIGNMENT_PATTERN.search(value_text)
        ):
            return rejected(
                "rejected_sensitive_query_value",
                query_parameter_count=query_parameter_count,
            )
        normalized_pairs.append((key, value_text))
        query_key_categories.append(key_category)

    validated_query = urlencode(normalized_pairs, doseq=True)
    query_value = normalized_pairs[0][1] if normalized_pairs else ""
    return _WorkspaceRouteRule(
        canonical_path=path_rule.canonical_path,
        rule_category=path_rule.rule_category,
        normalization_category=path_rule.normalization_category,
        accepted=True,
        validated_query=validated_query,
        allowlisted_query_key_categories=tuple(dict.fromkeys(query_key_categories)),
        query_parameter_count=query_parameter_count,
        query_value_length_bucket=(
            _workspace_query_value_length_bucket(query_value)
            if normalized_pairs
            else "none"
        ),
        query_value_character_class_category=(
            "ascii_navigation_attribution_safe" if normalized_pairs else "none"
        ),
        rejection_category="accepted",
    )


def _safe_auth_url_metadata(value: Any) -> dict[str, Any]:
    parsed = urlparse(str(value or "").strip())
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    if not host:
        host_category = "about_blank" if parsed.scheme == "about" else "blank_or_relative"
    elif host == "work.1688.com":
        host_category = "work_1688"
    elif host == "login.1688.com":
        host_category = "login_1688"
    elif host == "air.1688.com":
        host_category = "air_1688"
    elif "1688plus" in host or host.startswith(("plus.", "vip.")):
        host_category = "1688_plus"
    elif "mindx" in host:
        host_category = "mindx"
    elif host == "1688.com" or host.endswith(".1688.com"):
        host_category = "other_1688"
    elif host == "login.taobao.com":
        host_category = "login_taobao"
    elif host in {"passport.taobao.com", "aq.taobao.com", "sec.taobao.com"}:
        host_category = "taobao_security"
    elif host == "taobao.com" or host.endswith(".taobao.com"):
        host_category = "other_taobao"
    elif host in {
        "account.alibaba.com",
        "accounts.alibaba.com",
        "passport.alibaba.com",
        "login.alibaba.com",
    }:
        host_category = "alibaba_security"
    elif any(marker in host for marker in ("analytics", "mmstat", "log.", "track.")):
        host_category = "analytics"
    else:
        host_category = "external_or_unknown"

    workspace_route_rule = (
        _work_1688_buyer_workspace_route_rule(value)
        if host_category == "work_1688"
        else None
    )
    if workspace_route_rule is not None:
        path_category = (
            "buyer_workspace"
            if workspace_route_rule.accepted
            else "workspace_error"
            if workspace_route_rule.workspace_error
            else "unapproved_workspace_route"
        )
    elif host_category in {"login_1688", "login_taobao"}:
        path_category = (
            "unusual_login"
            if path.rstrip("/") == "/member/login_unusual.htm"
            else "login"
        )
    elif host_category == "air_1688":
        path_category = "authenticated_chat"
    elif host_category in {"taobao_security", "alibaba_security"}:
        path_category = "security_verification"
    elif host_category == "about_blank":
        path_category = "blank"
    elif host_category in {"1688_plus", "mindx", "analytics"}:
        path_category = "helper_or_secondary"
    elif not path or path == "/":
        path_category = "root"
    else:
        path_category = "other"

    query_keys = {
        key.casefold()
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    security_token_redacted = bool(
        parsed.fragment
        or any(
            sensitive_part in key
            for key in query_keys
            for sensitive_part in _SENSITIVE_URL_KEY_PARTS
        )
    )
    return {
        "host_category": host_category,
        "path_category": path_category,
        "query_present": bool(parsed.query),
        "security_token_redacted": security_token_redacted,
        "workspace_path_rule_category": (
            workspace_route_rule.rule_category
            if workspace_route_rule is not None
            else "not_applicable"
        ),
        "workspace_path_normalization_category": (
            workspace_route_rule.normalization_category
            if workspace_route_rule is not None
            else "not_applicable"
        ),
        "workspace_query_category": (
            workspace_route_rule.allowlisted_query_key_categories[0]
            if workspace_route_rule is not None
            and workspace_route_rule.allowlisted_query_key_categories
            else "none"
        ),
        "workspace_query_parameter_count": (
            workspace_route_rule.query_parameter_count
            if workspace_route_rule is not None
            else 0
        ),
        "workspace_query_value_length_bucket": (
            workspace_route_rule.query_value_length_bucket
            if workspace_route_rule is not None
            else "none"
        ),
        "workspace_query_value_character_class_category": (
            workspace_route_rule.query_value_character_class_category
            if workspace_route_rule is not None
            else "none"
        ),
    }


def _cold_workspace_path_category(value: Any) -> str:
    return _safe_auth_url_metadata(value)["path_category"]


def _validated_cold_workspace_target(
    value: Any,
) -> tuple[_ColdWorkspaceTarget | None, str]:
    raw_url = str(value or "").strip()
    parsed = urlparse(raw_url)
    metadata = _safe_auth_url_metadata(raw_url)
    workspace_route_rule = _work_1688_buyer_workspace_route_rule(raw_url)
    if (
        not workspace_route_rule.accepted
        or workspace_route_rule.canonical_path is None
    ):
        return None, workspace_route_rule.rejection_category

    # validated_query may hold the private live trace value. It remains only in
    # this in-memory target and must never be emitted through logging or status.
    target_url = parsed._replace(
        scheme="https",
        netloc="work.1688.com",
        path=workspace_route_rule.canonical_path,
        params="",
        query=workspace_route_rule.validated_query,
        fragment="",
    ).geturl()
    return (
        _ColdWorkspaceTarget(
            url=target_url,
            host_category=metadata["host_category"],
            path_category="buyer_workspace",
            query_present=bool(workspace_route_rule.validated_query),
            allowlisted_query_key_categories=(
                workspace_route_rule.allowlisted_query_key_categories
            ),
            query_parameter_count=workspace_route_rule.query_parameter_count,
            query_value_length_bucket=(
                workspace_route_rule.query_value_length_bucket
            ),
            query_value_character_class_category=(
                workspace_route_rule.query_value_character_class_category
            ),
            workspace_path_rule_category=workspace_route_rule.rule_category,
            workspace_path_normalization_category=(
                workspace_route_rule.normalization_category
            ),
        ),
        "accepted",
    )


def _inline_safe_url_label(value: Any) -> str:
    metadata = _safe_auth_url_metadata(value)
    return (
        "[url-redacted:"
        f"{metadata['host_category']}:{metadata['path_category']}:"
        f"query={'yes' if metadata['query_present'] else 'no'}]"
    )


def _safe_title_category(value: Any) -> str:
    text = str(value or "").strip()
    compact = re.sub(r"\s+", "", text).casefold()
    if not compact:
        return "none"
    if compact == "loading_url_redacted":
        return "loading_url"
    if compact == "url_title_redacted":
        return "url_title"
    if _is_buyer_workspace_title(text):
        return "buyer_workspace"
    category = _post_otp_title_category(text)
    if category != "other":
        return category
    return "1688_generic" if "1688" in compact else "other"


def _is_buyer_workspace_title(value: Any) -> bool:
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    normalized = re.sub(r"[\s\-_\u2013\u2014|:\uff1a]+", "", normalized)
    return normalized == f"1688{_BUYER_WORKSPACE_TITLE_MARKER}"


def _auth_negative_surface_is_relevant(detection: AuthPageDetection) -> bool:
    if detection.status in _SECURITY_CHALLENGE_STATUSES:
        return True
    return detection.url_host_category in {
        "work_1688",
        "login_1688",
        "login_taobao",
        "taobao_security",
        "alibaba_security",
    }


def _sanitize_auth_url(value: Any) -> str:
    raw_url = str(value or "").strip()
    if not raw_url:
        return ""
    parsed = urlparse(raw_url)
    hostname = parsed.hostname or ""
    safe_netloc = hostname
    try:
        if parsed.port is not None:
            safe_netloc = f"{hostname}:{parsed.port}"
    except ValueError:
        pass
    return parsed._replace(
        netloc=safe_netloc,
        path=_mask_sensitive_text(parsed.path),
        params="",
        query="",
        fragment="",
    ).geturl()


def _safe_log_value(key: str, value: Any) -> Any:
    safe_key = key.casefold()
    if safe_key in {
        "token",
        "otp",
        "cookie",
        "cookies",
        "profile",
        "profile_path",
        "html",
        "email",
        "exception",
        "phone",
        "phone_number",
        "mobile",
        "mobile_number",
        "account",
        "account_name",
        "username",
    } or safe_key.endswith(
        (
            "_token",
            "_otp",
            "_cookie",
            "_cookies",
            "_profile",
            "_profile_path",
            "_html",
            "_email",
            "_exception",
            "_phone",
            "_phone_number",
            "_mobile",
            "_mobile_number",
            "_account",
            "_account_name",
            "_username",
        )
    ):
        return "[redacted]"
    if isinstance(value, (list, tuple, set)):
        return [_safe_log_value(key, item) for item in value]
    if isinstance(value, dict):
        return {str(item_key): _safe_log_value(str(item_key), item) for item_key, item in value.items()}
    if isinstance(value, str):
        if (
            safe_key in {"url", "current_url", "page_url", "surface_url", "href"}
            or (
                safe_key.endswith("_url")
                and not safe_key.endswith("_url_category")
            )
        ):
            return _safe_auth_url_metadata(value)
        if (
            safe_key in {"title", "page_title", "surface_title"}
            or (
                safe_key.endswith("_title")
                and not safe_key.endswith("_title_category")
            )
        ):
            return _safe_title_category(value)
        return (
            _sanitize_auth_url(value)
            if key.casefold().endswith(("url", "urls"))
            else _mask_sensitive_text(value)
        )
    return value


async def _safe_page_title(page: Any) -> str | None:
    title_method = getattr(page, "title", None)
    if not callable(title_method):
        return None
    try:
        raw_title = str(await title_method() or "")
        if _HTTP_URL_PATTERN.search(raw_title):
            return (
                "loading_url_redacted"
                if raw_title.lstrip().casefold().startswith("loading")
                else "url_title_redacted"
            )
        title = re.sub(
            r"\s+",
            " ",
            _mask_sensitive_text(raw_title),
        ).strip()
    except Exception:
        return None
    return title[:160] or None


async def _safe_cookies(page: Any) -> list[dict[str, Any]]:
    try:
        context = getattr(page, "context")
        cookies = await context.cookies()
        return list(cookies or [])
    except Exception:
        return []


async def _cleanup_profile(telegram_user_id: int) -> Any:
    from app.browser.profile_1688_admin import cleanup_browser_profile_1688

    return await asyncio.to_thread(cleanup_browser_profile_1688, telegram_user_id)


async def _profile_process_ids(telegram_user_id: int) -> tuple[int, ...]:
    try:
        from app.browser.profile_1688_admin import get_browser_profile_status_1688

        status = await asyncio.to_thread(get_browser_profile_status_1688, telegram_user_id)
        return tuple(int(process_id) for process_id in status.matching_process_ids)
    except Exception:
        logger.debug(
            "user_1688_auth_process_diagnostics_failed telegram_user_id=%s",
            telegram_user_id,
            exc_info=True,
        )
        return ()


async def _profile_process_ids_strict(telegram_user_id: int) -> tuple[int, ...]:
    from app.browser.profile_1688_admin import get_browser_profile_status_1688

    status = await asyncio.to_thread(get_browser_profile_status_1688, telegram_user_id)
    return tuple(int(process_id) for process_id in status.matching_process_ids)


def _auth_login_url() -> str:
    return getenv(
        "SUPPLIER_1688_AUTH_LOGIN_URL",
        "https://login.1688.com/member/signin.htm",
    ).strip() or "https://login.1688.com/member/signin.htm"


def _approved_fresh_qr_login_url() -> str:
    login_url = _auth_login_url()
    parsed = urlparse(login_url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("fresh QR login entry is not approved") from exc
    approved_entries = {
        ("login.1688.com", "/member/signin.htm"),
        ("login.taobao.com", "/member/login.jhtml"),
    }
    if (
        parsed.scheme.casefold() != "https"
        or ((parsed.hostname or "").casefold(), parsed.path)
        not in approved_entries
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.query)
        or bool(parsed.fragment)
    ):
        raise ValueError("fresh QR login entry is not approved")
    return login_url


def _interactive_connect_landing_url() -> str:
    return INTERACTIVE_1688_LANDING_URL


def _auth_verify_url() -> str:
    return getenv(
        "SUPPLIER_1688_AUTH_VERIFY_URL",
        "https://work.1688.com/home",
    ).strip() or "https://work.1688.com/home"


def _canonical_initial_workspace_entry_url() -> str:
    candidate = _auth_verify_url()
    route_rule = _work_1688_buyer_workspace_route_rule(candidate)
    if (
        not route_rule.accepted
        or route_rule.canonical_path != "/home"
        or route_rule.query_parameter_count != 0
        or bool(route_rule.validated_query)
    ):
        raise ValueError("canonical Buyer Workspace entry is not approved")
    return urlparse(candidate)._replace(
        path=route_rule.canonical_path,
        params="",
        query="",
        fragment="",
    ).geturl()


def _is_authenticated_cold_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").casefold()
    return host in {"air.1688.com", "work.1688.com"}


def _is_login_page(page: Any) -> bool:
    host = (urlparse(str(getattr(page, "url", "") or "")).hostname or "").casefold()
    return host in {"login.1688.com", "login.taobao.com"}


def _is_explicit_manual_workspace_verification_surface(value: Any) -> bool:
    """Permit a manual raw-Chrome check to verify only the canonical homepage.

    This is a navigation eligibility check, not authentication evidence. The
    subsequent Buyer Workspace classifier remains the only path to connected.
    """

    try:
        parsed = urlparse(str(value or "").strip())
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme.casefold() == "https"
        and (parsed.hostname or "").casefold() == "www.1688.com"
        and port in {None, 443}
        and parsed.username is None
        and parsed.password is None
        and (parsed.path or "/") == "/"
        and not parsed.params
        and not parsed.query
        and not parsed.fragment
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _auth_session_is_current(auth_session_id: int, telegram_user_id: int, profile_dir: str | Path, *, session: Any, now: datetime, allow_elapsed: bool = False) -> bool:
    latest = await get_latest_user_1688_auth_session(telegram_user_id, session=session)
    return bool(latest and latest.id == auth_session_id and Path(latest.profile_dir).resolve(strict=False) == Path(profile_dir).resolve(strict=False) and latest.status not in {User1688AuthSessionStatus.REVOKED.value, User1688AuthSessionStatus.EXPIRED.value} and (allow_elapsed or (expires_at := _as_utc(latest.expires_at)) is not None and expires_at > _as_utc(now)))
user_1688_auth_browser_broker = User1688AuthBrowserBroker()
